import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_USER } from 'lib/api.mock'

import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'
import posthog from 'posthog-js'
import { EventType, IncrementalSource, eventWithTime } from 'posthog-js/rrweb-types'

import { lemonToast } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import * as domUtils from 'lib/utils/dom'
import * as retryImportModule from 'lib/utils/retryImport'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { sessionRecordingDataCoordinatorLogic } from 'scenes/session-recordings/player/sessionRecordingDataCoordinatorLogic'
import * as sessionRecordingDataCoordinatorLogicModule from 'scenes/session-recordings/player/sessionRecordingDataCoordinatorLogic'
import {
    sessionRecordingPlayerLogic,
    SessionRecordingPlayerMode,
} from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'
import { makeLogger } from 'scenes/session-recordings/player/utils/player-logging'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { MAX_SIDE_PANEL_ID } from '~/layout/ai/aiPanelIds'
import { aiPromptLogic } from '~/layout/ai/aiPromptLogic'
import { attachedContextLogic } from '~/layout/ai/attachedContextLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AvailableFeature, ExporterFormat, RecordingSegment, RecordingSnapshot, SessionPlayerState } from '~/types'

import { composerAttachmentsLogic } from 'products/posthog_ai/frontend/api/logics'
import { isUsableHeatmapUrl } from 'products/web_analytics/frontend/heatmaps/replayIframeData'

import { deletedRecordingsLogic } from '../deletedRecordingsLogic'
import { sessionRecordingEventUsageLogic } from '../sessionRecordingEventUsageLogic'
import {
    BLOB_SOURCE_V2,
    overrideSessionRecordingMocks,
    recordingMetaJson,
    setupSessionRecordingTest,
    snapshotsAsJSONLines,
} from './__mocks__/test-setup'
import { debugReplayChatLogic } from './player-meta/debugReplayChatLogic'
import { debugReplayFileName } from './player-meta/debugReplayPrompt'
import {
    findNewEvents,
    findSegmentForTimestamp,
    INSTANT_SKIP_INACTIVITY_THRESHOLD_MS,
    isPlayerFillingWindow,
    stripRrwebScriptShims,
} from './sessionRecordingPlayerLogic'
import { markLoaded } from './snapshot-store/test-utils'
import { snapshotDataLogic } from './snapshotDataLogic'
import { deleteRecording as deleteRecordingMock } from './utils/playerUtils'

jest.mock('./snapshot-processing/DecompressionWorkerManager')
jest.mock('./utils/playerUtils', () => ({
    ...jest.requireActual('./utils/playerUtils'),
    deleteRecording: jest.fn().mockResolvedValue(undefined),
}))

const makeEvent = (timestamp: number, type: number = EventType.IncrementalSnapshot): eventWithTime =>
    ({ timestamp, type, data: { source: IncrementalSource.MouseMove } }) as unknown as eventWithTime

describe('findNewEvents', () => {
    it.each([
        {
            description: 'forward-only: new events appended at end',
            all: [100, 200, 300, 400, 500],
            current: [100, 200, 300],
            expected: [400, 500],
        },
        {
            description: 'backward: new events inserted before existing',
            all: [100, 200, 300, 400, 500],
            current: [300, 400, 500],
            expected: [100, 200],
        },
        {
            description: 'mixed: new events at both ends',
            all: [100, 200, 300, 400, 500],
            current: [200, 300, 400],
            expected: [100, 500],
        },
        {
            description: 'equal timestamps: correctly counts duplicates',
            all: [100, 100, 100, 200],
            current: [100, 100],
            expected: [100, 200],
        },
        {
            description: 'no new events',
            all: [100, 200, 300],
            current: [100, 200, 300],
            expected: [],
        },
        {
            description: 'empty current: all events are new',
            all: [100, 200, 300],
            current: [],
            expected: [100, 200, 300],
        },
        {
            description: 'interleaved: new events fill gaps',
            all: [100, 150, 200, 250, 300],
            current: [100, 200, 300],
            expected: [150, 250],
        },
    ])('$description', ({ all, current, expected }) => {
        const allSnapshots = all.map((ts) => makeEvent(ts))
        const currentEvents = current.map((ts) => makeEvent(ts))
        const result = findNewEvents(allSnapshots, currentEvents)
        expect(result.map((e) => e.timestamp)).toEqual(expected)
    })
})

describe('isUsableHeatmapUrl', () => {
    it.each([
        [undefined, false],
        ['', false],
        ['   ', false],
        // mobile snapshots with no captured href resolve to the literal 'unknown'
        ['unknown', false],
        ['https://example.com/pricing', true],
    ] as const)('isUsableHeatmapUrl(%s) → %s', (input, expected) => {
        expect(isUsableHeatmapUrl(input)).toBe(expected)
    })
})

describe('stripRrwebScriptShims', () => {
    const countTag = (html: string, tag: string): number => (html.match(new RegExp(`<${tag}\\b`, 'gi')) || []).length

    it.each([
        { description: 'empty string', input: '' },
        { description: 'no noscript tags', input: '<head></head><body><div>hello</div></body>' },
    ])('passes through unchanged when there is nothing to strip ($description)', ({ input }) => {
        expect(stripRrwebScriptShims(input)).toBe(input)
    })

    it('removes inline-script shims (noscript with SCRIPT_PLACEHOLDER body)', () => {
        const input = '<head></head><body><p>real</p><noscript>SCRIPT_PLACEHOLDER</noscript></body>'
        const output = stripRrwebScriptShims(input)
        expect(output).not.toContain('SCRIPT_PLACEHOLDER')
        expect(output).not.toContain('<noscript')
        expect(output).toContain('<p>real</p>')
    })

    it('removes external-script shims (noscript with src/type/async attrs)', () => {
        const input =
            '<head><noscript type="text/javascript" async="" src="https://cdn.example.com/array.js"></noscript></head><body></body>'
        const output = stripRrwebScriptShims(input)
        expect(output).not.toContain('<noscript')
        expect(output).not.toContain('cdn.example.com/array.js')
    })

    it('removes every noscript when many appear in a row (the reported repro)', () => {
        const input =
            '<head>' +
            '<noscript type="text/javascript" async="" src="https://pcdn.example.com/array.js"></noscript>' +
            '<noscript>SCRIPT_PLACEHOLDER</noscript>' +
            '<noscript>SCRIPT_PLACEHOLDER</noscript>' +
            '</head><body><h1>page</h1></body>'
        const output = stripRrwebScriptShims(input)
        expect(countTag(output, 'noscript')).toBe(0)
        expect(output).not.toContain('SCRIPT_PLACEHOLDER')
        expect(output).toContain('<h1>page</h1>')
    })

    it('preserves surrounding DOM structure (head + body content)', () => {
        const input =
            '<head><title>t</title><noscript>SCRIPT_PLACEHOLDER</noscript></head>' +
            '<body><main><p>kept</p></main></body>'
        const output = stripRrwebScriptShims(input)
        expect(output).toContain('<title>t</title>')
        expect(output).toContain('<main><p>kept</p></main>')
        expect(countTag(output, 'noscript')).toBe(0)
    })
})

describe('findSegmentForTimestamp', () => {
    const makeSegment = (
        overrides: Partial<RecordingSegment> & Pick<RecordingSegment, 'startTimestamp' | 'endTimestamp'>
    ): RecordingSegment => ({
        kind: 'window',
        isActive: true,
        durationMs: overrides.endTimestamp - overrides.startTimestamp,
        windowId: 1,
        ...overrides,
    })

    const segments: RecordingSegment[] = [
        makeSegment({ startTimestamp: 1000, endTimestamp: 2000, windowId: 1 }),
        makeSegment({ kind: 'gap', startTimestamp: 2000, endTimestamp: 3000, windowId: 1, isActive: false }),
        makeSegment({ startTimestamp: 3000, endTimestamp: 5000, windowId: 2 }),
    ]

    it('returns null for undefined timestamp', () => {
        expect(findSegmentForTimestamp(segments, undefined)).toBeNull()
    })

    it('returns null for empty segments', () => {
        expect(findSegmentForTimestamp([], 1500)).toBeNull()
    })

    it('returns the matching segment when timestamp is in range', () => {
        const result = findSegmentForTimestamp(segments, 1500)
        expect(result).toEqual(segments[0])
    })

    it('returns the matching segment at exact start boundary', () => {
        expect(findSegmentForTimestamp(segments, 1000)).toEqual(segments[0])
    })

    it('returns the matching segment at exact end boundary', () => {
        expect(findSegmentForTimestamp(segments, 2000)).toEqual(segments[0])
    })

    it('returns gap segment when timestamp is in a gap', () => {
        const result = findSegmentForTimestamp(segments, 2500)
        expect(result).toEqual(segments[1])
    })

    it('falls back to first segment with windowId when timestamp is before all segments', () => {
        const result = findSegmentForTimestamp(segments, 500)
        expect(result).toEqual(segments[0])
        expect(result?.windowId).toBe(1)
    })

    it('falls back to last segment with windowId when timestamp is after all segments', () => {
        const result = findSegmentForTimestamp(segments, 9999)
        expect(result).toEqual(segments[2])
        expect(result?.windowId).toBe(2)
    })

    it('skips segments without windowId when falling back', () => {
        const segmentsWithLeadingGap: RecordingSegment[] = [
            makeSegment({ kind: 'gap', startTimestamp: 0, endTimestamp: 1000, windowId: undefined, isActive: false }),
            makeSegment({ startTimestamp: 1000, endTimestamp: 2000, windowId: 1 }),
        ]

        const result = findSegmentForTimestamp(segmentsWithLeadingGap, -500)
        expect(result?.windowId).toBe(1)
    })

    it('returns synthetic buffer as last resort when no segment has windowId and timestamp is before', () => {
        const segmentsWithoutWindowId: RecordingSegment[] = [
            makeSegment({ startTimestamp: 1000, endTimestamp: 2000, windowId: undefined }),
        ]

        const result = findSegmentForTimestamp(segmentsWithoutWindowId, 500)
        expect(result?.kind).toBe('buffer')
        expect(result?.windowId).toBe(undefined)
        expect(result?.startTimestamp).toBe(500)
        expect(result?.endTimestamp).toBe(999)
    })

    it('returns synthetic buffer as last resort when no segment has windowId and timestamp is after', () => {
        const segmentsWithoutWindowId: RecordingSegment[] = [
            makeSegment({ startTimestamp: 1000, endTimestamp: 2000, windowId: undefined }),
        ]

        const result = findSegmentForTimestamp(segmentsWithoutWindowId, 3000)
        expect(result?.kind).toBe('buffer')
        expect(result?.windowId).toBe(undefined)
        expect(result?.startTimestamp).toBe(3000)
        expect(result?.endTimestamp).toBe(2001)
    })
})

describe('sessionRecordingPlayerLogic', () => {
    let logic: ReturnType<typeof sessionRecordingPlayerLogic.build>
    const mockWarn = jest.fn()

    beforeEach(() => {
        console.warn = mockWarn
        mockWarn.mockClear()
        setupSessionRecordingTest({
            snapshotSources: [BLOB_SOURCE_V2],
        })
        featureFlagLogic.mount()
        logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test', blobV2PollingDisabled: true })
        logic.mount()
    })

    describe('core assumptions', () => {
        it('mounts other logics', async () => {
            await expectLogic(logic).toMount([
                sessionRecordingEventUsageLogic,
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }),
                playerSettingsLogic,
            ])
        })
    })

    describe('inactivity segment traversal', () => {
        const START = 1682952380877
        const inactiveSegment = (kind: 'gap' | 'window', durationMs: number): RecordingSegment =>
            ({
                kind,
                isActive: false,
                startTimestamp: START,
                endTimestamp: START + durationMs,
                durationMs,
                windowId: kind === 'window' ? 1 : undefined,
            }) as RecordingSegment

        it.each([
            [
                'seeks over a gap past the threshold while playing',
                'gap',
                INSTANT_SKIP_INACTIVITY_THRESHOLD_MS + 1,
                true,
                true,
            ],
            ['fast-forwards a gap exactly at the threshold', 'gap', INSTANT_SKIP_INACTIVITY_THRESHOLD_MS, true, false],
            [
                'does not seek when paused, even over the threshold',
                'gap',
                INSTANT_SKIP_INACTIVITY_THRESHOLD_MS + 1,
                false,
                false,
            ],
            ['fast-forwards a dense inactive window of any length', 'window', 35 * 3600 * 1000, true, false],
        ] as const)('%s', async (_name, kind, durationMs, playing, expectSeek) => {
            if (!playing) {
                logic.actions.setPause()
            }
            logic.actions.setCurrentTimestamp(START)
            const segment = inactiveSegment(kind, durationMs)
            const expectation = expectLogic(logic, () => logic.actions.setCurrentSegment(segment))
            if (expectSeek) {
                await expectation.toDispatchActions([logic.actionCreators.seekToTimestamp(segment.endTimestamp)])
            } else {
                await expectation
                    .toDispatchActions([logic.actionCreators.setSkippingInactivity(true)])
                    .toNotHaveDispatchedActions(['seekToTimestamp'])
            }
        })
    })

    describe('end of recording', () => {
        // Reaching the end pauses the player, and currentPlayerState only reports SKIP while playing,
        // so the rewind control already replaces the "Skipping inactivity" overlay without touching the
        // flag. The flag also drives playerSpeed, so it must survive end-of-recording: a rewind back into
        // a trailing inactive stretch lands in the same segment, which does not recompute it, and clearing
        // it there would make that dead time play at 1x.
        it('keeps the inactivity-skip flag so a rewind into a trailing inactive stretch still skips', async () => {
            logic.actions.setSkippingInactivity(true)
            expect(logic.values.isSkippingInactivity).toBe(true)

            await expectLogic(logic, () => logic.actions.setEndReached(true)).toMatchValues({
                isSkippingInactivity: true,
            })
        })
    })

    describe('debug with PostHog AI', () => {
        const startDebugHandoff = (): {
            attachments: ReturnType<typeof composerAttachmentsLogic.build>
            releaseChunk: () => void
            restore: () => void
        } => {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.PHAI_SANDBOX_MODE], {
                [FEATURE_FLAGS.PHAI_SANDBOX_MODE]: true,
            })
            const attachments = composerAttachmentsLogic({ attachmentsKey: MAX_SIDE_PANEL_ID })
            attachments.mount()
            attachedContextLogic.mount()
            debugReplayChatLogic.mount()
            aiPromptLogic.mount()
            sidePanelStateLogic.mount()
            router.actions.push(urls.replaySingle('2'))
            const realRetryImport = retryImportModule.retryImport
            let releaseChunk = (): void => {}
            const chunkLoaded = new Promise<void>((resolve) => {
                releaseChunk = resolve
            })
            const loadChunk = jest.spyOn(retryImportModule, 'retryImport').mockImplementation(async (factory) => {
                await chunkLoaded
                return realRetryImport(factory)
            })
            ;(document as any).exitFullscreen = async (): Promise<void> => {}
            logic.actions.debugRecordingWithAI('Debug this recording', false)
            return {
                attachments,
                releaseChunk,
                restore: () => {
                    loadChunk.mockRestore()
                    delete (document as any).exitFullscreen
                },
            }
        }

        it('waits for the chat of the request it hands off when clicked again during the load', async () => {
            const { releaseChunk, restore } = startDebugHandoff()

            try {
                await waitFor(() => expect(debugReplayChatLogic.values.pendingDebugChat).not.toBeNull(), {
                    timeout: 5000,
                })
                logic.actions.debugRecordingWithAI('Debug this recording', false)
                await new Promise((resolve) => setTimeout(resolve, 50))
                releaseChunk()

                await waitFor(() =>
                    expect(debugReplayChatLogic.values.pendingDebugChat?.requestId).toBe(
                        aiPromptLogic.values.pendingPrompts.sidepanel?.id
                    )
                )
                expect(aiPromptLogic.values.pendingPrompts.sidepanel?.files?.map(({ name }) => name)).toEqual([
                    debugReplayFileName('2'),
                ])
            } finally {
                restore()
            }
        })

        it.each([false, true])(
            'unstages only its own data when the handoff is cancelled, retried %s',
            async (retried) => {
                const { attachments, releaseChunk, restore } = startDebugHandoff()

                try {
                    await waitFor(() => expect(debugReplayChatLogic.values.pendingDebugChat).not.toBeNull(), {
                        timeout: 5000,
                    })
                    expect(attachments.values.attachments).toHaveLength(0)
                    expect(Object.keys(attachedContextLogic.values.providers)).toContain('replay-debug-test-2')

                    const retryItems = [{ type: 'text', value: 'retry' }]
                    if (retried) {
                        attachedContextLogic.actions.registerContext('replay-debug-test-2', retryItems)
                    }
                    router.actions.push(urls.replay())
                    releaseChunk()

                    await waitFor(() => expect(attachments.values.attachments).toHaveLength(0))
                    expect(attachedContextLogic.values.providers['replay-debug-test-2']).toEqual(
                        retried ? retryItems : undefined
                    )
                    expect(debugReplayChatLogic.values.pendingDebugChat).toBeNull()
                    expect(aiPromptLogic.values.pendingPrompts.sidepanel).toBeNull()
                } finally {
                    restore()
                }
            }
        )
    })

    describe('fullscreen across recordings', () => {
        afterEach(() => {
            delete (document as any).fullscreenElement
            delete (document as any).fullscreenEnabled
            delete (document as any).exitFullscreen
            document.body.replaceChildren()
        })

        it.each([
            { given: 'its own element is fullscreen', keep: true, fullscreen: 'player', expected: true },
            { given: 'another element is fullscreen', keep: true, fullscreen: 'body', expected: false },
            { given: 'the opener did not opt in', keep: undefined, fullscreen: 'player', expected: false },
            {
                given: 'its own element fills the window as a popover',
                keep: true,
                fullscreen: 'popover',
                expected: true,
            },
            {
                given: 'the opener did not opt in to a popover',
                keep: undefined,
                fullscreen: 'popover',
                expected: false,
            },
        ] as const)('isFullScreen is $expected at mount when $given', ({ keep, fullscreen, expected }) => {
            const playerElement = document.createElement('div')
            playerElement.requestFullscreen = jest.fn().mockResolvedValue(undefined)
            if (fullscreen === 'popover') {
                playerElement.setAttribute('popover', 'manual')
            } else {
                Object.defineProperty(document, 'fullscreenElement', {
                    configurable: true,
                    get: () => (fullscreen === 'player' ? playerElement : document.body),
                })
            }

            logic.unmount()
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
                playerRef: { current: playerElement },
                keepFullScreenAcrossRecordings: keep,
            })
            logic.mount()

            expect(logic.values.isFullScreen).toBe(expected)
            expect(playerElement.requestFullscreen).not.toHaveBeenCalled()
            expect(playerElement.hasAttribute('popover')).toBe(fullscreen === 'popover' && expected)
        })

        it.each([
            { given: 'has the Fullscreen API', fullscreenEnabled: true, popover: null, native: true },
            { given: 'has no Fullscreen API', fullscreenEnabled: false, popover: 'manual', native: false },
        ])('the full screen toggle works when the browser $given', async (testCase) => {
            const playerElement = document.body.appendChild(document.createElement('div'))
            let fullscreenElement: Element | null = null
            playerElement.requestFullscreen = async () => {
                fullscreenElement = playerElement
            }
            document.exitFullscreen = async () => {
                fullscreenElement = null
            }
            playerElement.showPopover = () => {}
            Object.defineProperty(document, 'fullscreenElement', {
                configurable: true,
                get: () => fullscreenElement,
            })
            Object.defineProperty(document, 'fullscreenEnabled', {
                configurable: true,
                get: () => testCase.fullscreenEnabled,
            })

            logic.unmount()
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
                playerRef: { current: playerElement },
            })
            logic.mount()

            await expectLogic(logic, () => logic.actions.setIsFullScreen(true)).toFinishAllListeners()
            expect(playerElement.getAttribute('popover')).toBe(testCase.popover)
            expect(document.fullscreenElement).toBe(testCase.native ? playerElement : null)
            expect(isPlayerFillingWindow()).toBe(!testCase.native)

            await expectLogic(logic, () => logic.actions.setIsFullScreen(false)).toFinishAllListeners()
            expect(playerElement.hasAttribute('popover')).toBe(false)
            expect(document.fullscreenElement).toBeNull()
            expect(isPlayerFillingWindow()).toBe(false)
        })
    })

    describe('terminal data failures', () => {
        // Give-up signals must surface as a player error even when partial data already loaded —
        // otherwise the affected range buffers forever with no error shown.
        it.each(['snapshotProcessingFailed', 'snapshotSourceLoadExhausted'] as const)(
            '%s sets a player error',
            (action) => {
                const consoleError = jest.spyOn(console, 'error').mockImplementation(() => {})
                logic.actions[action]()
                expect(logic.values.playerError).toBe(action)
                consoleError.mockRestore()
            }
        )
    })

    describe('currentPlayerTime clamping', () => {
        // Mock recording: start=1682952380877, end=1682952392745, durationMs=11868
        const START = 1682952380877
        const DURATION = 11868

        it.each([
            { description: 'before start', timestamp: START - 1000, expected: 0 },
            { description: 'at start', timestamp: START, expected: 0 },
            { description: 'at midpoint', timestamp: START + 5000, expected: 5000 },
            { description: 'at end', timestamp: START + DURATION, expected: DURATION },
            { description: 'beyond end', timestamp: START + DURATION + 5000, expected: DURATION },
        ])('clamps to [$expected] when $description', async ({ timestamp, expected }) => {
            await expectLogic(logic).toDispatchActions([
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMetaSuccess,
            ])

            logic.actions.setCurrentTimestamp(timestamp)

            expect(logic.values.currentPlayerTime).toBe(expected)
        })
    })

    describe('loading session core', () => {
        it('loads metadata and snapshots by default', async () => {
            silenceKeaLoadersErrors()

            await expectLogic(logic).toDispatchActionsInAnyOrder([
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMeta,
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMetaSuccess,
            ])

            expect(logic.values.sessionPlayerData).toMatchSnapshot()

            await expectLogic(logic).toDispatchActions([
                snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSources,
                snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSourcesSuccess,
            ])
        })

        it('loads metadata and snapshots if autoplay', async () => {
            logic.unmount()
            logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test', autoPlay: true })
            logic.mount()

            silenceKeaLoadersErrors()

            await expectLogic(logic).toDispatchActions([
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingData,
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMeta,
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMetaSuccess,
                snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSources,
                logic.actionTypes.setPlay,
                snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSourcesSuccess,
            ])

            expect(logic.values.sessionPlayerData).toMatchSnapshot()

            resumeKeaLoadersErrors()
        })

        it('stays paused if autoplay is off', async () => {
            logic.unmount()
            logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test', autoPlay: false })
            logic.mount()

            silenceKeaLoadersErrors()

            await expectLogic(logic).toDispatchActions([
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMetaSuccess,
                snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSourcesSuccess,
            ])

            expect(logic.values.playingState).toEqual(SessionPlayerState.PAUSE)

            resumeKeaLoadersErrors()
        })

        it('marks as viewed once playing', async () => {
            logic.unmount()
            logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test', autoPlay: true })
            logic.mount()

            silenceKeaLoadersErrors()

            await expectLogic(logic).toDispatchActions([logic.actionTypes.setPlay, logic.actionTypes.markViewed])

            resumeKeaLoadersErrors()
        })

        it('load snapshot errors and triggers error state', async () => {
            silenceKeaLoadersErrors()
            // the player deliberately reports the missing snapshots via console.error
            const consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation()

            logic.unmount()
            overrideSessionRecordingMocks({
                getMocks: {
                    '/api/environments/:team_id/session_recordings/:id/snapshots': () => [500, { status: 0 }],
                    '/api/projects/:team_id/session_recordings/:id/snapshots': () => [500, { status: 0 }],
                },
            })
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                autoPlay: true,
            })

            logic.mount()

            await expectLogic(logic, () => {
                logic.actions.seekToTime(50) // greater than null buffered time
            })
                .toDispatchActions([
                    'seekToTimestamp',
                    snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSourcesFailure,
                ])
                .toFinishAllListeners()
                .toDispatchActions(['setPlayerError'])
                .toNotHaveDispatchedActions(['markViewed'])

            expect(logic.values).toMatchObject({
                sessionPlayerData: {
                    person: recordingMetaJson.person,
                    snapshotsByWindowId: {},
                    bufferedToTime: 0,
                },
                playerError: 'loadSnapshotSourcesFailure',
            })
            expect(consoleErrorSpy).toHaveBeenCalledWith('PostHog Recording Playback Error: No snapshots loaded')

            consoleErrorSpy.mockRestore()
            resumeKeaLoadersErrors()
        })

        it('ensures the cache initialization is reset after the player is unmounted', async () => {
            logic.unmount()
            logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test' })
            logic.mount()

            await expectLogic(logic).toDispatchActions([
                sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes.loadRecordingMetaSuccess,
                'initializePlayerFromStart',
            ])
            expect(logic.cache.hasInitialized).toBeTruthy()

            logic.unmount()
            expect(logic.cache.hasInitialized).toBeFalsy()
        })

        // Seeking past the end of a recording should not leave the player
        // stuck buffering. See #53686, #53893.
        it('handles out-of-range ?t= parameter without getting stuck', async () => {
            logic.unmount()
            router.actions.push('/replay/2', { t: '999' })

            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()

            await expectLogic(logic)
                .toDispatchActions([
                    sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actionTypes
                        .loadRecordingMetaSuccess,
                    'initializePlayerFromStart',
                ])
                .toFinishAllListeners()

            // The player must have a valid timestamp and not be stuck in
            // an unrecoverable state. endReached may legitimately be true
            // here — updateAnimation detects end-of-recording after the
            // normal BUFFER → load cycle completes. The important thing
            // is the player initialized (didn't get stuck before
            // tryInitReplayer) and isn't permanently buffering.
            const start = logic.values.sessionPlayerData.start?.valueOf() ?? 0
            expect(logic.values.currentTimestamp).toBeGreaterThanOrEqual(start)
            expect(logic.values.isBuffering).toBe(false)
        })

        it('re-seeks a deep link only when the linked time changes or the same URL is pushed again', async () => {
            logic.unmount()
            router.actions.push('/replay/2', { t: 5 })
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()

            await expectLogic(logic).toDispatchActions(['initializePlayerFromStart']).toFinishAllListeners()

            const start = logic.values.sessionPlayerData.start?.valueOf() ?? 0
            logic.actions.setCurrentTimestamp(start + 8000)

            await expectLogic(logic, () => {
                router.actions.push('/replay/2', { t: 5, inspectorSideBar: true })
            }).toFinishAllListeners()
            expect(logic.values.currentTimestamp).toBe(start + 8000)

            await expectLogic(logic, () => {
                router.actions.push('/replay/2', { t: 5, inspectorSideBar: true })
            }).toFinishAllListeners()
            expect(logic.values.currentTimestamp).toBe(start + 5000)
        })
    })

    describe('seek renderability clamping', () => {
        // Mock recording meta: start=1682952380877
        const START = 1682952380877
        const LATE_FS_TS = START + 300000

        // Fresh blob keys ('8'/'9') — re-using the default mocks' key '0' would make
        // setSources silently inherit the entry already loaded from the mocks instead
        // of the snapshots seeded here
        const SOURCE_A = {
            source: 'blob_v2',
            blob_key: '8',
            start_timestamp: new Date(START).toISOString(),
            end_timestamp: new Date(START + 60000).toISOString(),
        }
        const SOURCE_B = {
            source: 'blob_v2',
            blob_key: '9',
            start_timestamp: new Date(START + 60000).toISOString(),
            end_timestamp: new Date(LATE_FS_TS + 60000).toISOString(),
        }

        const makeSnapshot = (
            timestamp: number,
            type: EventType,
            windowId: number = 1,
            data: Record<string, any> = {}
        ): RecordingSnapshot => ({ timestamp, type, windowId, data }) as unknown as RecordingSnapshot

        const inc = (timestamp: number): RecordingSnapshot => makeSnapshot(timestamp, EventType.IncrementalSnapshot)
        const fs = (timestamp: number): RecordingSnapshot => makeSnapshot(timestamp, EventType.FullSnapshot)
        const meta = (timestamp: number): RecordingSnapshot => makeSnapshot(timestamp, EventType.Meta)
        const idle = (timestamp: number): RecordingSnapshot =>
            makeSnapshot(timestamp, EventType.Custom, 1, { tag: 'sessionIdle', payload: {} })
        // second-window events for the multi-window cases
        const w2inc = (timestamp: number): RecordingSnapshot =>
            makeSnapshot(timestamp, EventType.IncrementalSnapshot, 2)
        const w2fs = (timestamp: number): RecordingSnapshot => makeSnapshot(timestamp, EventType.FullSnapshot, 2)
        const w2move = (timestamp: number): RecordingSnapshot =>
            makeSnapshot(timestamp, EventType.IncrementalSnapshot, 2, { source: IncrementalSource.MouseMove })
        // a continuously active second window, the shape that animates a cursor over a blank document
        const w2moves = (fromTimestamp: number, toTimestamp: number): RecordingSnapshot[] => {
            const moves: RecordingSnapshot[] = []
            for (let timestamp = fromTimestamp; timestamp <= toTimestamp; timestamp += 5000) {
                moves.push(w2move(timestamp))
            }
            return moves
        }
        // an ACTIVE first-window event, so the segmenter splits a real window-1 segment before it
        const w1move = (timestamp: number): RecordingSnapshot =>
            makeSnapshot(timestamp, EventType.IncrementalSnapshot, 1, { source: IncrementalSource.MouseMove })
        const w1moves = (fromTimestamp: number, toTimestamp: number): RecordingSnapshot[] => {
            const moves: RecordingSnapshot[] = []
            for (let timestamp = fromTimestamp; timestamp <= toTimestamp; timestamp += 5000) {
                moves.push(w1move(timestamp))
            }
            return moves
        }

        // one-minute-per-source blob fixtures matching the store test helpers
        const makeBlobSources = (
            blobKeys: string[]
        ): { source: string; blob_key: string; start_timestamp: string; end_timestamp: string }[] =>
            blobKeys.map((blobKey, index) => ({
                source: 'blob_v2',
                blob_key: blobKey,
                start_timestamp: new Date(START + index * 60000).toISOString(),
                end_timestamp: new Date(START + (index + 1) * 60000).toISOString(),
            }))

        // Seeds the snapshot store and the coordinator's processed snapshots (which
        // segments derive from) directly, bypassing the network loading machinery.
        // Passing null leaves that source unloaded.
        const seedRecording = (
            firstSourceSnapshots: RecordingSnapshot[] | null,
            secondSourceSnapshots: RecordingSnapshot[]
        ): void => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            dataLogic.actions.loadSnapshotSourcesSuccess([SOURCE_A, SOURCE_B] as any)
            const store = dataLogic.cache.store
            const processed: RecordingSnapshot[] = []
            if (firstSourceSnapshots) {
                markLoaded(store, 0, firstSourceSnapshots)
                processed.push(...firstSourceSnapshots)
            }
            markLoaded(store, 1, secondSourceSnapshots)
            processed.push(...secondSourceSnapshots)
            dataLogic.actions.storeUpdated()
            sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actions.setProcessedSnapshots(processed)
        }

        // `durationMs` caps the reported spans, and the default mock recording is only 11 seconds
        // long, so each case states the metadata duration its fixture needs.
        const mountWithRecordingDuration = async (recordingDurationSeconds: number): Promise<void> => {
            logic.unmount()
            overrideSessionRecordingMocks({
                getMocks: {
                    '/api/environments/:team_id/session_recordings/:id': {
                        ...recordingMetaJson,
                        recording_duration: recordingDurationSeconds,
                    },
                },
            })
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()
            await expectLogic(logic)
                .toDispatchActions([snapshotDataLogic({ sessionRecordingId: '2' }).actionTypes.loadSnapshotSources])
                .toFinishAllListeners()
        }

        beforeEach(async () => {
            await mountWithRecordingDuration(360)
        })

        // assertions below run synchronously after the seek dispatch — kea listeners
        // run synchronously up to their first await, and draining listeners instead
        // would let the animation loop advance the playhead past the asserted value

        it.each([
            {
                description: 'clamps a seek into a dead zone forward to the next full snapshot',
                firstSourceSnapshots: [inc(START), inc(START + 1000)],
                secondSourceSnapshots: [fs(LATE_FS_TS)],
                seekTo: START + 1000,
                expectedTimestamp: LATE_FS_TS,
                expectedError: null,
                expectsClampEvent: true,
            },
            {
                // the seek target lies beyond the first source, so the scheduler enters
                // seek mode — the unplayable verdict must still win over buffering
                description: 'errors when fully loaded and no full snapshot exists anywhere',
                firstSourceSnapshots: [inc(START), inc(START + 1000)],
                secondSourceSnapshots: [inc(START + 61000), inc(START + 62000)],
                seekTo: START + 61500,
                expectedTimestamp: START + 61500,
                expectedError: 'noPlayableFullSnapshot',
                expectsClampEvent: false,
            },
            {
                description: 'does not interfere when a full snapshot exists before the seek position',
                firstSourceSnapshots: [fs(START), inc(START + 1000)],
                secondSourceSnapshots: [inc(LATE_FS_TS)],
                seekTo: START + 1000,
                expectedTimestamp: START + 1000,
                expectedError: null,
                expectsClampEvent: false,
            },
        ])(
            '$description',
            ({
                firstSourceSnapshots,
                secondSourceSnapshots,
                seekTo,
                expectedTimestamp,
                expectedError,
                expectsClampEvent,
            }) => {
                seedRecording(firstSourceSnapshots, secondSourceSnapshots)
                const captureSpy = jest.spyOn(posthog, 'capture')
                captureSpy.mockClear()
                logic.actions.setPause()

                logic.actions.seekToTimestamp(seekTo)

                expect(logic.values.currentTimestamp).toBe(expectedTimestamp)
                expect(logic.values.playerError).toBe(expectedError)
                const clampCalls = captureSpy.mock.calls.filter(
                    ([eventName]) => eventName === 'recording player seek clamped to next full snapshot'
                )
                expect(clampCalls).toHaveLength(expectsClampEvent ? 1 : 0)
                if (expectsClampEvent) {
                    expect(clampCalls[0][1]).toMatchObject({
                        seekTimestamp: seekTo,
                        clampedToTimestamp: expectedTimestamp,
                    })
                }
            }
        )

        it('does not clamp or capture when a null currentTimestamp is forwarded during player init', () => {
            // Some callers (e.g. the setPlayer listener) forward currentTimestamp
            // while it still holds its initial null — that must not be coerced to 0
            // and clamped to the FullSnapshot with telemetry on every player init
            seedRecording([inc(START), inc(START + 1000)], [fs(LATE_FS_TS)])
            const captureSpy = jest.spyOn(posthog, 'capture')
            captureSpy.mockClear()

            logic.actions.seekToTimestamp(null as unknown as number)

            const clampCalls = captureSpy.mock.calls.filter(
                ([eventName]) => eventName === 'recording player seek clamped to next full snapshot'
            )
            expect(clampCalls).toHaveLength(0)
            expect(logic.values.currentTimestamp).not.toBe(LATE_FS_TS)
        })

        it("re-targets the loader when a window-blind seek is satisfied by another window's full snapshot", async () => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            const coordinator = sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' })
            const sources = makeBlobSources(['10', '11', '12', '13', '14', '15'])
            const seekTarget = START + 250000

            dataLogic.actions.loadSnapshotSourcesSuccess(sources as any)
            const store = dataLogic.cache.store
            // a loaded tail keeps the recording end past the seek target, which sits in unloaded territory with no known windowId
            const tail = [inc(START + 295000)]
            markLoaded(store, 5, tail)
            dataLogic.actions.storeUpdated()
            coordinator.actions.setProcessedSnapshots(tail)
            logic.actions.setPause()

            logic.actions.seekToTimestamp(seekTarget)
            expect(logic.values.isBuffering).toBe(true)

            // the seek window arrives: window 2's FullSnapshot satisfies the window-blind canPlayAt while window 1's FullSnapshot sits in the still-unloaded first source
            const arrived = [
                inc(START + 65000),
                inc(START + 125000),
                inc(START + 185000),
                w2fs(START + 245000),
                inc(START + 248000),
                inc(START + 252000),
            ]
            await expectLogic(dataLogic, () => {
                markLoaded(store, 1, [arrived[0]])
                markLoaded(store, 2, [arrived[1]])
                markLoaded(store, 3, [arrived[2]])
                markLoaded(store, 4, arrived.slice(3))
                dataLogic.actions.storeUpdated()
                coordinator.actions.setProcessedSnapshots([...arrived, ...tail])
            }).toDispatchActions([
                (action) =>
                    action.type === dataLogic.actionTypes.loadSnapshotsForSource &&
                    action.payload.sources?.[0]?.blob_key === '10',
            ])

            expect(logic.values.isBuffering).toBe(true)
            expect(logic.values.playerError).toBeNull()
        })

        it("loads the gap window's full snapshot when another window's newer one already satisfies the seek", async () => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            const coordinator = sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' })
            dataLogic.actions.loadSnapshotSourcesSuccess(makeBlobSources(['10', '11', '12', '13', '14', '15']) as any)
            const store = dataLogic.cache.store
            const loaded: RecordingSnapshot[][] = [
                w1moves(START + 61000, START + 116000),
                [...w1moves(START + 121000, START + 176000), w2fs(START + 180000)],
                w1moves(START + 181000, START + 236000),
                [...w1moves(START + 241000, START + 241000), w1move(START + 262000), w1move(START + 296000)],
                w1moves(START + 301000, START + 356000),
            ]
            loaded.forEach((snapshots, index) => markLoaded(store, index + 1, snapshots))
            dataLogic.actions.storeUpdated()
            coordinator.actions.setProcessedSnapshots(loaded.flat())
            logic.actions.setPause()

            await expectLogic(dataLogic, () => {
                logic.actions.seekToTimestamp(START + 250000)
            }).toDispatchActions([
                (action) =>
                    action.type === dataLogic.actionTypes.loadSnapshotsForSource &&
                    action.payload.sources?.[0]?.blob_key === '10',
            ])
            expect(logic.values.currentSegment?.kind).toBe('gap')
            expect(logic.values.isBuffering).toBe(true)
        })

        it('clamps to a recovery full snapshot even when a preceding gap owns its boundary timestamp', () => {
            // Window 2's recovery FullSnapshot at +70s sits right after window-1 activity, so the micro-gap ending at its timestamp is attributed to window 1 and that inferred windowId must not veto the only usable recovery point.
            seedRecording(
                [fs(START), inc(START + 1000)],
                [
                    w2inc(START + 61000),
                    w2inc(START + 62000),
                    w1move(START + 63000),
                    w1move(START + 64000),
                    w2fs(START + 70000),
                    w2inc(START + 71000),
                    w1move(START + 75000),
                ]
            )
            logic.actions.setPause()

            logic.actions.seekToTimestamp(START + 61500)

            expect(logic.values.playerError).toBeNull()
            expect(logic.values.currentTimestamp).toBe(START + 70000)
        })

        it('keeps buffering instead of over-clamping while sources before the recovery point are unloaded', () => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            const sources = makeBlobSources(['20', '21', '22'])
            dataLogic.actions.loadSnapshotSourcesSuccess(sources as any)
            const store = dataLogic.cache.store
            // window 1 has no FullSnapshot in its loaded head; the unloaded middle source could still contain one earlier than the loaded island's
            const head = [inc(START), inc(START + 1000)]
            const island = [fs(START + 130000), inc(START + 131000)]
            markLoaded(store, 0, head)
            markLoaded(store, 2, island)
            dataLogic.actions.storeUpdated()
            sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' }).actions.setProcessedSnapshots([
                ...head,
                ...island,
            ])
            logic.actions.setPause()

            logic.actions.seekToTimestamp(START + 500)

            expect(logic.values.isBuffering).toBe(true)
            expect(logic.values.currentTimestamp).toBe(START + 500)
        })

        it('re-derives a stale current segment when segments reshape under a paused playhead', async () => {
            const coordinator = sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' })
            const initial = [fs(START), inc(START + 1000), inc(START + 11000)]
            seedRecording(initial, [])
            logic.actions.setPause()

            logic.actions.seekToTimestamp(START + 5000)
            expect(logic.values.currentSegment?.kind).toBe('gap')

            // processing later synthesizes activity around the playhead, reshaping the gap into a window segment
            const reshaped = [fs(START), inc(START + 1000), w1move(START + 4900), inc(START + 5100), inc(START + 11000)]
            await expectLogic(logic, () => {
                coordinator.actions.setProcessedSnapshots(reshaped)
            }).toFinishAllListeners()

            expect(logic.values.currentSegment).toMatchObject({ kind: 'window', windowId: 1 })
        })

        it('does not recommit the current segment when only its boundaries drift', async () => {
            const coordinator = sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' })
            seedRecording([fs(START), inc(START + 1000), inc(START + 11000)], [])
            logic.actions.setPause()

            logic.actions.seekToTimestamp(START + 5000)
            expect(logic.values.currentSegment).toMatchObject({ kind: 'gap', windowId: 1 })

            // live recordings drift segment boundaries on every poll; recommitting would re-seek rrweb each time
            coordinator.actions.setProcessedSnapshots([fs(START), inc(START + 1000), inc(START + 13000)])
            await new Promise((r) => setTimeout(r, 400))

            // the stale boundary is retained, proving no recommit (and no rrweb re-seek) happened
            expect(logic.values.currentSegment).toMatchObject({ kind: 'gap', endTimestamp: START + 11000 })
        })

        it('revives a dead loading chain from syncPlayerState while still buffering', async () => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            seedRecording(null, [inc(START + 61000), inc(START + 62000)])
            logic.actions.setPause()

            // an inactive player swallows the seek-time load kick, leaving the chain dead the same way repeated fetch failures do
            dataLogic.cache.playerActive = false
            logic.actions.seekToTimestamp(START + 61500)
            expect(logic.values.isBuffering).toBe(true)
            dataLogic.cache.playerActive = true

            // the periodic buffering re-check must restart loading, not just re-derive the verdict
            await expectLogic(dataLogic, () => {
                logic.actions.syncPlayerState()
            }).toDispatchActions([
                (action) =>
                    action.type === dataLogic.actionTypes.loadSnapshotsForSource &&
                    action.payload.sources?.[0]?.blob_key === '8',
            ])
        })

        it.each([
            {
                description: 'inside a window segment',
                secondSourceSnapshots: [inc(START + 61000), inc(START + 62000)],
                seekTo: START + 61500,
                expectedSegmentKind: 'window',
            },
            {
                description: 'inside an inactivity gap',
                secondSourceSnapshots: [w1move(START + 61000), w1move(START + 90000)],
                seekTo: START + 75000,
                expectedSegmentKind: 'gap',
            },
        ])(
            'buffers while earlier data that could contain a full snapshot is still loading, $description',
            ({ secondSourceSnapshots, seekTo, expectedSegmentKind }) => {
                // The first source is unloaded — it could still contain the window's
                // FullSnapshot, so a seek into the second source's FullSnapshot-less data
                // must buffer, not clamp
                seedRecording(null, secondSourceSnapshots)

                logic.actions.seekToTimestamp(seekTo)

                expect(logic.values.currentSegment?.kind).toBe(expectedSegmentKind)
                expect(logic.values.isBuffering).toBe(true)
                expect(logic.values.playerError).toBeNull()
                expect(logic.values.currentTimestamp).toBe(seekTo)
            }
        )

        // Same fully-loaded, no-full-snapshot-anywhere data as the "errors when fully loaded"
        // case above. Both sides of the ingestion grace boundary: while within it the missing
        // FullSnapshot may still arrive, so the seek buffers (and keeps loading sources) instead
        // of the terminal error; once past it the missing data is definitive and the seek errors.
        it.each([
            {
                description: 'buffers and keeps polling while a recent recording is still ingesting',
                withinGracePeriod: true,
                expectedError: null,
                expectedBuffering: true,
                expectedWaitingForIngestion: true,
            },
            {
                description: 'errors once the ingestion grace period has elapsed',
                withinGracePeriod: false,
                expectedError: 'noPlayableFullSnapshot',
                expectedBuffering: false,
                expectedWaitingForIngestion: false,
            },
        ])('$description', ({ withinGracePeriod, expectedError, expectedBuffering, expectedWaitingForIngestion }) => {
            const graceSpy = jest
                .spyOn(sessionRecordingDataCoordinatorLogicModule, 'isWithinIngestionGracePeriod')
                .mockReturnValue(withinGracePeriod)
            try {
                seedRecording([inc(START), inc(START + 1000)], [inc(START + 61000), inc(START + 62000)])
                logic.actions.setPause()

                logic.actions.seekToTimestamp(START + 61500)

                expect(logic.values.playerError).toBe(expectedError)
                expect(logic.values.isBuffering).toBe(expectedBuffering)
                expect(logic.values.isWaitingForIngestion).toBe(expectedWaitingForIngestion)
                expect(logic.values.currentTimestamp).toBe(START + 61500)
            } finally {
                graceSpy.mockRestore()
            }
        })

        it('flips a stuck still-ingesting recording to the terminal error once grace lapses', () => {
            // The afterMount BUFFERING_REEVALUATION_INTERVAL_MS interval re-runs syncPlayerState;
            // this asserts that payload directly (no timer): a recording buffering on waitingForIngestion
            // transitions to the terminal error the next time syncPlayerState runs after the grace
            // period has elapsed — without any new snapshot data arriving.
            const graceSpy = jest
                .spyOn(sessionRecordingDataCoordinatorLogicModule, 'isWithinIngestionGracePeriod')
                .mockReturnValue(true)
            try {
                seedRecording([inc(START), inc(START + 1000)], [inc(START + 61000), inc(START + 62000)])
                logic.actions.setPause()
                logic.actions.seekToTimestamp(START + 61500)
                expect(logic.values.isBuffering).toBe(true)
                expect(logic.values.playerError).toBeNull()

                // grace lapses, no new data arrives — the periodic nudge re-reads the now-definitive
                // verdict and surfaces the terminal error
                graceSpy.mockReturnValue(false)
                logic.actions.syncPlayerState()

                expect(logic.values.playerError).toBe('noPlayableFullSnapshot')
            } finally {
                graceSpy.mockRestore()
            }
        })

        it.each([
            {
                description: 'reports the leading unplayable span when the initial full snapshot is late',
                firstSourceSnapshots: [inc(START), inc(START + 1000)],
                secondSourceSnapshots: [fs(LATE_FS_TS)],
                expectedLeadingUnplayableMs: LATE_FS_TS - START,
                expectedHasLate: true,
            },
            {
                description: 'reports no unplayable span when a full snapshot exists at the start',
                firstSourceSnapshots: [fs(START), inc(START + 1000)],
                secondSourceSnapshots: [inc(LATE_FS_TS)],
                expectedLeadingUnplayableMs: 0,
                expectedHasLate: false,
            },
            {
                description: 'reports no unplayable span when no full snapshot exists anywhere',
                firstSourceSnapshots: [inc(START), inc(START + 1000)],
                secondSourceSnapshots: [inc(START + 61000), inc(START + 62000)],
                expectedLeadingUnplayableMs: 0,
                expectedHasLate: false,
            },
            {
                description: 'measures the span but does not flag a late snapshot below the warning threshold',
                firstSourceSnapshots: [inc(START), fs(START + 5000)],
                secondSourceSnapshots: [inc(LATE_FS_TS)],
                expectedLeadingUnplayableMs: 5000,
                expectedHasLate: false,
            },
            {
                // multi-window: the first window renders from its own start, so a later window
                // lacking a full snapshot must not extend the leading unplayable span
                description: 'does not flag when the first window renders but a later window lacks a full snapshot',
                firstSourceSnapshots: [fs(START), inc(START + 1000)],
                secondSourceSnapshots: [w2inc(START + 61000), w2inc(START + 62000)],
                expectedLeadingUnplayableMs: 0,
                expectedHasLate: false,
            },
            {
                description:
                    'does not flag an idle gap where only a backdated sessionIdle event precedes the full snapshot',
                firstSourceSnapshots: [idle(START)],
                secondSourceSnapshots: [fs(LATE_FS_TS), inc(LATE_FS_TS + 1000)],
                expectedLeadingUnplayableMs: 0,
                expectedHasLate: false,
            },
            {
                // rrweb emits Meta and FullSnapshot together, so Meta alone means the FullSnapshot was dropped
                description: 'flags a lost leading snapshot when only its Meta event survives',
                firstSourceSnapshots: [meta(START)],
                secondSourceSnapshots: [fs(LATE_FS_TS), inc(LATE_FS_TS + 1000)],
                expectedLeadingUnplayableMs: LATE_FS_TS - START,
                expectedHasLate: true,
            },
            {
                description: 'flags a lost leading snapshot when the missing content is in a later window',
                firstSourceSnapshots: [idle(START)],
                secondSourceSnapshots: [
                    w2inc(START + 61000),
                    w2inc(START + 62000),
                    w2fs(LATE_FS_TS),
                    w2inc(LATE_FS_TS + 1000),
                ],
                expectedLeadingUnplayableMs: LATE_FS_TS - START,
                expectedHasLate: true,
            },
        ])(
            '$description',
            ({ firstSourceSnapshots, secondSourceSnapshots, expectedLeadingUnplayableMs, expectedHasLate }) => {
                seedRecording(firstSourceSnapshots, secondSourceSnapshots)

                expect(logic.values.leadingUnplayableMs).toBe(expectedLeadingUnplayableMs)
                expect(logic.values.hasLateFullSnapshot).toBe(expectedHasLate)
            }
        )

        it.each([
            {
                description: 'reports at most the recording length when the start is skewed before the recording',
                recordingDurationSeconds: 60,
            },
            {
                // the clamped span fills the whole timeline here, so gating the warning on it would
                // hide the warning exactly where every second of the recording is unplayable
                description: 'still warns when the recording is no longer than the warning threshold',
                recordingDurationSeconds: 15,
            },
        ])('$description', async ({ recordingDurationSeconds }) => {
            // A skewed start drags `start` back but not the metadata duration the timeline is capped to,
            // so the raw offset to the first full snapshot claims more time than the recording holds.
            await mountWithRecordingDuration(recordingDurationSeconds)
            seedRecording([inc(START), inc(START + 1000)], [fs(LATE_FS_TS)])

            expect(logic.values.leadingUnplayableMs).toBe(logic.values.sessionPlayerData.durationMs)
            expect(logic.values.leadingUnplayableMs).toBeLessThan(LATE_FS_TS - START)
            expect(logic.values.hasLateFullSnapshot).toBe(true)
        })

        it.each([
            {
                // the reported symptom: window 2 opens and only sends mouse moves, so it animates a
                // cursor over a document rrweb never built
                description: 'reports the span of a later window that never sent a full snapshot',
                secondSourceSnapshots: [w1move(START + 61000), ...w2moves(START + 62000, START + 122000)],
                expectedUnrenderableWindowMs: 60000,
                expectedHasUnrenderable: true,
            },
            {
                description: 'stops the span at the full snapshot a later window eventually sends',
                secondSourceSnapshots: [
                    w1move(START + 61000),
                    ...w2moves(START + 62000, START + 117000),
                    w2fs(START + 122000),
                    w2inc(START + 123000),
                ],
                expectedUnrenderableWindowMs: 60000,
                expectedHasUnrenderable: true,
            },
            {
                description: 'reports nothing when a later window opens with its own full snapshot',
                secondSourceSnapshots: [
                    w1move(START + 61000),
                    w2fs(START + 62000),
                    ...w2moves(START + 67000, START + 122000),
                ],
                expectedUnrenderableWindowMs: 0,
                expectedHasUnrenderable: false,
            },
            {
                // a viewer moving between tabs interleaves the windows, and window 1 still plays
                description: 'leaves out the window that plays normally between two spans of a damaged one',
                secondSourceSnapshots: [
                    w1move(START + 61000),
                    ...w2moves(START + 62000, START + 82000),
                    w1move(START + 87000),
                    w1move(START + 92000),
                    ...w2moves(START + 97000, START + 117000),
                ],
                expectedUnrenderableWindowMs: 50000,
                expectedHasUnrenderable: true,
            },
            {
                description: 'does not flag a later window whose span is only a backdated idle event',
                secondSourceSnapshots: [
                    w1move(START + 61000),
                    makeSnapshot(START + 62000, EventType.Custom, 2, { tag: 'sessionIdle', payload: {} }),
                ],
                expectedUnrenderableWindowMs: 0,
                expectedHasUnrenderable: false,
            },
        ])('$description', ({ secondSourceSnapshots, expectedUnrenderableWindowMs, expectedHasUnrenderable }) => {
            seedRecording([fs(START), inc(START + 1000)], secondSourceSnapshots)

            expect(logic.values.unrenderableWindowMs).toBe(expectedUnrenderableWindowMs)
            expect(logic.values.hasUnrenderableWindow).toBe(expectedHasUnrenderable)
            // the leading span selector still owns the recording's first window
            expect(logic.values.leadingUnplayableMs).toBe(0)
        })

        it('reports the first window when it goes blank again after the leading span', () => {
            // window 1 never sends a full snapshot, so the leading span recovers on window 2's
            // instead, and playback back in window 1 has nothing to clamp to
            seedRecording(
                [w1move(START), w2fs(START + 5000), ...w2moves(START + 10000, START + 55000)],
                w1moves(START + 61000, START + 91000)
            )

            expect(logic.values.leadingUnplayableMs).toBe(5000)
            expect(logic.values.hasLateFullSnapshot).toBe(false)
            expect(logic.values.unrenderableWindowSpans).toEqual([
                { startTimestamp: START + 61000, endTimestamp: START + 91000 },
            ])
            expect(logic.values.hasUnrenderableWindow).toBe(true)
        })

        // The leading span reports everything up to its handover point, so a later window that is
        // blank before that point is time the banner and the telemetry already count.
        it.each([
            {
                description: 'drops a later window span the leading span already covers',
                firstSourceSnapshots: [idle(START)],
                secondSourceSnapshots: [
                    w2inc(START + 61000),
                    w2inc(START + 62000),
                    w2fs(LATE_FS_TS),
                    w2inc(LATE_FS_TS + 1000),
                ],
                expectedLeadingUnplayableMs: LATE_FS_TS - START,
                expectedUnrenderableWindowMs: 0,
                expectedHasUnrenderable: false,
            },
            {
                // window 1 recovers on its own late full snapshot, and window 2 stays blank across it
                description: 'keeps only the part of a later window span that follows the handover',
                firstSourceSnapshots: [idle(START)],
                secondSourceSnapshots: [
                    ...w2moves(START + 61000, START + 111000),
                    fs(START + 116000),
                    w1move(START + 117000),
                    w1move(START + 122000),
                    ...w2moves(START + 127000, START + 177000),
                ],
                expectedLeadingUnplayableMs: 116000,
                expectedUnrenderableWindowMs: 55000,
                expectedHasUnrenderable: true,
            },
        ])(
            '$description',
            ({
                firstSourceSnapshots,
                secondSourceSnapshots,
                expectedLeadingUnplayableMs,
                expectedUnrenderableWindowMs,
                expectedHasUnrenderable,
            }) => {
                seedRecording(firstSourceSnapshots, secondSourceSnapshots)

                expect(logic.values.leadingUnplayableMs).toBe(expectedLeadingUnplayableMs)
                expect(logic.values.unrenderableWindowMs).toBe(expectedUnrenderableWindowMs)
                expect(logic.values.hasUnrenderableWindow).toBe(expectedHasUnrenderable)
            }
        )

        it('leaves a recording with no full snapshot at all to the unplayable takeover', () => {
            // the full-screen error replaces the player here, so a banner behind it would count
            // recordings this warning never helped
            seedRecording(
                [w1move(START), w1move(START + 5000)],
                [w1move(START + 61000), ...w2moves(START + 66000, START + 126000)]
            )

            expect(logic.values.unrenderableWindowSpans).toEqual([])
            expect(logic.values.hasUnrenderableWindow).toBe(false)
        })

        it('holds the unrenderable-window warning back while earlier data is still loading', () => {
            seedRecording(null, [w1move(START + 61000), ...w2moves(START + 62000, START + 122000)])

            expect(logic.values.unrenderableWindowSpans).toEqual([])
            expect(logic.values.hasUnrenderableWindow).toBe(false)
        })

        // Builds a stand-in replayer whose iframe document has (or lacks) a <head>. rrweb throws
        // synchronously when it rebuilds a full snapshot on a document without a head, which is the
        // WebKit failure this recovery path guards against.
        const fakeReplayer = (head: HTMLElement | null, events: RecordingSnapshot[] = []): any => {
            const throwWhenHeadless = (): void => {
                if (!head) {
                    throw new TypeError("null is not an object (evaluating 'doc.head.appendChild')")
                }
            }
            return {
                iframe: { contentDocument: { head } },
                play: jest.fn(throwWhenHeadless),
                pause: jest.fn(throwWhenHeadless),
                getCurrentTime: jest.fn(() => 0),
                setConfig: jest.fn(),
                on: jest.fn(),
                destroy: jest.fn(),
                // rrweb's addEvent hands the event to its state machine in a microtask, not synchronously
                addEvent: jest.fn((event: RecordingSnapshot) => {
                    void Promise.resolve().then(() => events.push(event))
                }),
                service: { state: { context: { events } } },
            }
        }

        const pausedWithReplayer = async (events?: RecordingSnapshot[]): Promise<any> => {
            const replayer = fakeReplayer(document.createElement('head'), events)
            logic.actions.setPause()
            await expectLogic(logic, () => {
                logic.actions.setPlayer({ replayer, windowId: 1 })
            }).toFinishAllListeners()
            return replayer
        }

        it('re-inits the replayer instead of reporting a playback failure when the iframe has no head', async () => {
            seedRecording([fs(START), inc(START + 1000), inc(START + 11000)], [])
            logic.actions.setPause()

            const captureSpy = jest.spyOn(posthog, 'captureException')
            const tryInitReplayerSpy = jest.spyOn(logic.actions, 'tryInitReplayer')
            captureSpy.mockClear()
            tryInitReplayerSpy.mockClear()

            await expectLogic(logic, () => {
                logic.actions.setPlayer({ replayer: fakeReplayer(null), windowId: 1 })
            }).toFinishAllListeners()

            expect(tryInitReplayerSpy).toHaveBeenCalled()
            expect(captureSpy).not.toHaveBeenCalledWith(
                expect.anything(),
                expect.objectContaining({ feature: 'session-recording-replayer-playback' })
            )
            expect(logic.values.playerError).not.toBe('replayerPlaybackFailure')
        })

        it('redraws the first page when a paused seek lands between the first Meta and its FullSnapshot', async () => {
            seedRecording([meta(START), fs(START + 200), ...w1moves(START + 300, START + 50000)], [])
            const replayer = await pausedWithReplayer()
            logic.actions.seekToTimestamp(START + 30000)
            replayer.pause.mockClear()

            logic.actions.seekToTimestamp(START)

            expect(logic.values.currentTimestamp).toBe(START)
            expect(replayer.pause).toHaveBeenLastCalledWith(200)
        })

        it('redraws the loaded window when a paused seek lands in a gap between two windows', async () => {
            seedRecording(
                [fs(START), ...w1moves(START + 1000, START + 20000)],
                [w2fs(START + 70000), w2inc(START + 71000), w2inc(START + 75000)]
            )
            const replayer = await pausedWithReplayer()
            logic.actions.seekToTimestamp(START + 10000)
            replayer.pause.mockClear()

            logic.actions.seekToTimestamp(START + 40000)

            expect(logic.values.currentSegment?.kind).toBe('gap')
            expect(logic.values.currentSegment?.windowId).toBeUndefined()
            expect(replayer.pause).toHaveBeenLastCalledWith(40000)
            // playback reads the playhead from this, and the loaded window's frozen clock would stall it in the gap
            expect(logic.values.fromRRWebPlayerTime(40000)).toBeUndefined()
        })

        it('redraws a paused frame with the events of sources that arrive after the seek', async () => {
            const dataLogic = snapshotDataLogic({ sessionRecordingId: '2' })
            const coordinator = sessionRecordingDataCoordinatorLogic({ sessionRecordingId: '2' })
            const firstSource = [fs(START), ...w1moves(START + 1000, START + 20000)]
            const replayerEvents = [...firstSource]
            const replayer = await pausedWithReplayer(replayerEvents)
            const redraws: [number | undefined, number][] = []
            replayer.pause.mockImplementation((offset?: number) => redraws.push([offset, replayerEvents.length]))

            dataLogic.actions.loadSnapshotSourcesSuccess(makeBlobSources(['20', '21', '22']) as any)
            const store = dataLogic.cache.store
            // a second window's tail keeps the recording end past the target, and no window covers the span between
            const tail = [w2fs(START + 150000), w2inc(START + 151000)]
            markLoaded(store, 0, firstSource)
            markLoaded(store, 2, tail)
            dataLogic.actions.storeUpdated()
            coordinator.actions.setProcessedSnapshots([...firstSource, ...tail])
            dataLogic.cache.playerActive = false
            logic.actions.seekToTimestamp(START + 90000)
            expect(logic.values.isBuffering).toBe(true)
            expect(logic.values.currentSegment?.windowId).toBeUndefined()
            redraws.length = 0

            const middleSource = w1moves(START + 61000, START + 96000)
            await expectLogic(logic, () => {
                markLoaded(store, 1, middleSource)
                dataLogic.actions.storeUpdated()
                coordinator.actions.setProcessedSnapshots([...firstSource, ...middleSource, ...tail])
            }).toFinishAllListeners()

            expect(logic.values.isBuffering).toBe(false)
            expect(redraws.at(-1)).toEqual([90000, firstSource.length + middleSource.length])
        })
    })

    describe('delete session recording', () => {
        const mockedDeleteRecording = deleteRecordingMock as jest.MockedFunction<typeof deleteRecordingMock>

        beforeEach(() => {
            mockedDeleteRecording.mockResolvedValue(undefined)
        })

        it('calls onRecordingDeleted callback when provided', async () => {
            silenceKeaLoadersErrors()
            const onRecordingDeleted = jest.fn()
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '3',
                playerKey: 'test',
                blobV2PollingDisabled: true,
                onRecordingDeleted,
            })
            logic.mount()

            await expectLogic(logic, () => {
                logic.actions.deleteRecording()
            })
                .toDispatchActions(['deleteRecording'])
                .toFinishAllListeners()

            expect(mockedDeleteRecording).toHaveBeenCalledWith('3')
            expect(onRecordingDeleted).toHaveBeenCalled()
            resumeKeaLoadersErrors()
        })

        it('does not navigate away after delete', async () => {
            silenceKeaLoadersErrors()
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '3',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()
            router.actions.push(urls.replaySingle('3'))
            const pathBefore = router.values.location.pathname

            await expectLogic(logic, () => {
                logic.actions.deleteRecording()
            })
                .toDispatchActions(['deleteRecording'])
                .toFinishAllListeners()

            expect(router.values.location.pathname).toEqual(pathBefore)
            expect(mockedDeleteRecording).toHaveBeenCalledWith('3')
            resumeKeaLoadersErrors()
        })

        it('does not mark recording as deleted when API call fails', async () => {
            silenceKeaLoadersErrors()
            mockedDeleteRecording.mockRejectedValue(new Error('API error'))

            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '3',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()
            deletedRecordingsLogic.mount()

            await expectLogic(logic, () => {
                logic.actions.deleteRecording()
            })
                .toDispatchActions(['deleteRecording'])
                .toFinishAllListeners()

            expect(deletedRecordingsLogic.values.deletedRecordingIds.has('3')).toBe(false)
            resumeKeaLoadersErrors()
        })
    })

    describe('matching', () => {
        const listOfMatchingEvents = [
            { uuid: '1', timestamp: '2022-06-01T12:00:00.000Z', session_id: '1', window_id: '1' },
            { uuid: '2', timestamp: '2022-06-01T12:01:00.000Z', session_id: '1', window_id: '1' },
            { uuid: '3', timestamp: '2022-06-01T12:02:00.000Z', session_id: '1', window_id: '1' },
        ]

        it('initialized through props', async () => {
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '3',
                playerKey: 'test',
                matchingEventsMatchType: {
                    matchType: 'uuid',
                    matchedEvents: listOfMatchingEvents,
                },
                skipToFirstMatchingEvent: true,
            })
            logic.mount()
            await expectLogic(logic).toMatchValues({
                skipToFirstMatchingEvent: true,
                logicProps: expect.objectContaining({
                    matchingEventsMatchType: {
                        matchType: 'uuid',
                        matchedEvents: listOfMatchingEvents,
                    },
                }),
            })
        })
        it('changes when filter results change', async () => {
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '4',
                playerKey: 'test',
                matchingEventsMatchType: {
                    matchType: 'uuid',
                    matchedEvents: listOfMatchingEvents,
                },
            })
            logic.mount()
            await expectLogic(logic).toMatchValues({
                logicProps: expect.objectContaining({
                    matchingEventsMatchType: {
                        matchType: 'uuid',
                        matchedEvents: listOfMatchingEvents,
                    },
                }),
            })
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '4',
                playerKey: 'test',
                matchingEventsMatchType: {
                    matchType: 'uuid',
                    matchedEvents: listOfMatchingEvents.slice(0, 1),
                },
            })
            logic.mount()
            await expectLogic(logic).toMatchValues({
                logicProps: expect.objectContaining({
                    matchingEventsMatchType: {
                        matchType: 'uuid',
                        matchedEvents: listOfMatchingEvents.slice(0, 1),
                    },
                }),
            })
        })
    })

    describe('the logger override', () => {
        it('captures replayer warnings and logs to window stores', () => {
            const categories: string[] = []
            const logger = makeLogger((category) => categories.push(category))

            logger.logger.warn('[replayer]', 'test')
            logger.logger.warn('[replayer]', 'test2')
            logger.logger.log('[replayer]', 'test3')

            expect((window as any).__posthog_player_warnings).toEqual([
                ['[replayer]', 'test'],
                ['[replayer]', 'test2'],
            ])
            expect((window as any).__posthog_player_logs).toEqual([['[replayer]', 'test3']])
            expect(categories).toEqual(['test', 'test2'])
        })

        it('calls onWarning with categorized message per warning', () => {
            const categories: string[] = []
            const logger = makeLogger((category) => categories.push(category))

            logger.logger.warn('[replayer]', 'Unknown tag: custom-element')
            logger.logger.warn('[replayer]', 'Unknown tag: custom-element')
            logger.logger.warn('[replayer]', 'Mutation target not found')

            expect(categories).toEqual([
                'Unknown tag: custom-element',
                'Unknown tag: custom-element',
                'Mutation target not found',
            ])
        })

        it('filters out ignored warnings', () => {
            const categories: string[] = []
            const logger = makeLogger((category) => categories.push(category))

            logger.logger.warn('[replayer]', 'Could not find node with id 42. Skipping mutation.')
            logger.logger.warn('[replayer]', 'Could not find node with id 99. Skipping mutation.')
            logger.logger.warn('[replayer]', 'Unknown tag: custom-element')

            expect(categories).toEqual(['Unknown tag: custom-element'])
        })
    })

    describe('recording viewed summary event', () => {
        describe('play_time_ms tracking', () => {
            const startPlaying = (): void => {
                logic.actions.setPlay()
                logic.actions.endBuffer()
            }

            beforeEach(() => {
                jest.useFakeTimers({
                    now: new Date('2024-02-07T00:00:01.123Z'),
                })
                logic.unmount()
                logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test' })
                logic.mount()
            })

            it('initializes playingTimeTracking correctly', () => {
                expect(logic.values.playingTimeTracking).toEqual({
                    state: 'paused',
                    lastTimestamp: null,
                    watchTime: 0,
                    bufferTime: 0,
                    firstPlayTime: undefined,
                    firstPlayStartTime: undefined,
                })
            })

            it('sets buffering state with startBuffer', () => {
                expect(logic.values.playingTimeTracking.lastTimestamp).toBeNull()

                logic.actions.setPlay()
                logic.actions.startBuffer()

                expect(logic.values.playingTimeTracking.state).toBe('buffering')
                expect(logic.values.playingTimeTracking.lastTimestamp).not.toBeNull()
            })

            it('tracks buffer time', () => {
                logic.actions.setPlay()
                logic.actions.startBuffer()
                jest.advanceTimersByTime(1500)
                logic.actions.endBuffer()

                expect(logic.values.playingTimeTracking.bufferTime).toBe(1500)
                expect(logic.values.playingTimeTracking.watchTime).toBe(0)
            })

            it('transitions to playing after endBuffer', () => {
                startPlaying()

                expect(logic.values.playingTimeTracking.state).toBe('playing')
            })

            it('accumulates watch time during play', () => {
                startPlaying()
                jest.advanceTimersByTime(1000)
                logic.actions.setPause()

                expect(logic.values.playingTimeTracking.watchTime).toBe(1000)
            })

            it('separates play and buffer time when alternating', () => {
                const playFor = (ms: number): void => {
                    startPlaying()
                    jest.advanceTimersByTime(ms)
                    logic.actions.setPause()
                }

                const bufferFor = (ms: number): void => {
                    logic.actions.startBuffer()
                    jest.advanceTimersByTime(ms)
                    logic.actions.endBuffer()
                }

                playFor(1000)
                bufferFor(1000)
                playFor(1000)
                bufferFor(1000)
                playFor(1000)
                bufferFor(1000)
                playFor(1000)

                expect(logic.values.playingTimeTracking.watchTime).toBe(4000)
                expect(logic.values.playingTimeTracking.bufferTime).toBe(3000)
            })

            it('preserves buffer time on repeated endBuffer calls', () => {
                logic.actions.setPlay()
                logic.actions.startBuffer()
                jest.advanceTimersByTime(1000)
                logic.actions.endBuffer()

                const bufferTime = logic.values.playingTimeTracking.bufferTime

                logic.actions.endBuffer()
                logic.actions.endBuffer()
                logic.actions.endBuffer()

                expect(logic.values.playingTimeTracking.bufferTime).toBe(bufferTime)
            })

            describe('time_to_first_play_ms tracking', () => {
                it('preserves firstPlayTime after buffer interrupts post-threshold', () => {
                    startPlaying()
                    jest.advanceTimersByTime(1000)
                    jest.runOnlyPendingTimers()

                    expect(logic.values.playingTimeTracking.firstPlayTime).toBe(0)

                    logic.actions.startBuffer()
                    jest.runOnlyPendingTimers()

                    expect(logic.values.playingTimeTracking.firstPlayTime).toBe(0)
                })

                it('records firstPlayTime only once', () => {
                    startPlaying()
                    jest.advanceTimersByTime(1000)
                    jest.runOnlyPendingTimers()

                    const firstPlayTime = logic.values.playingTimeTracking.firstPlayTime

                    logic.actions.setPause()
                    logic.actions.setPlay()
                    jest.advanceTimersByTime(2000)
                    jest.runOnlyPendingTimers()

                    expect(logic.values.playingTimeTracking.firstPlayTime).toBe(firstPlayTime)
                })

                it('retries tracking after early interruption', () => {
                    jest.advanceTimersByTime(500)

                    logic.actions.setPause()
                    expect(logic.values.playingTimeTracking.firstPlayTime).toBeUndefined()

                    startPlaying()
                    jest.runOnlyPendingTimers()

                    expect(logic.values.playingTimeTracking.firstPlayTime).toBe(500)
                })
            })
        })

        describe('recording viewed summary analytics', () => {
            it('captures all required analytics properties on unmount', () => {
                jest.useFakeTimers()
                logic.unmount()
                logic = sessionRecordingPlayerLogic({ sessionRecordingId: '2', playerKey: 'test' })
                logic.mount()

                const mockCapture = jest.fn()
                ;(posthog as any).capture = mockCapture

                logic.actions.setPlay()
                logic.actions.endBuffer()
                jest.advanceTimersByTime(1001)
                logic.actions.setPause()

                logic.actions.incrementClickCount()
                logic.cache.rrwebWarningCount = 2
                logic.actions.incrementErrorCount()

                logic.unmount()

                expect(mockCapture).toHaveBeenCalledWith(
                    'recording viewed summary',
                    expect.objectContaining({
                        recording_id: '2',
                        viewed_time_ms: expect.any(Number),
                        play_time_ms: expect.any(Number),
                        buffer_time_ms: expect.any(Number),
                        time_to_first_play_ms: expect.any(Number),
                        rrweb_warning_count: 2,
                        error_count_during_recording_playback: 1,
                        engagement_score: 1,
                        recording_duration_ms: 0,
                        recording_age_ms: undefined,
                    })
                )
                expect(mockCapture.mock.calls[0][1].time_to_first_play_ms).toBe(0)
            })

            it('captures "no playtime summary" event when play_time_ms is 0', async () => {
                const mockCapture = jest.fn()
                ;(posthog as any).capture = mockCapture

                logic.unmount()

                expect(mockCapture).toHaveBeenCalledWith(
                    'recording viewed with no playtime summary',
                    expect.objectContaining({
                        viewed_time_ms: expect.any(Number),
                        play_time_ms: 0,
                        buffer_time_ms: 0,
                        engagement_score: 0,
                    })
                )
            })

            it('calculates engagement score based on click count', async () => {
                const mockCapture = jest.fn()
                ;(posthog as any).capture = mockCapture

                logic.actions.incrementClickCount()
                logic.actions.incrementClickCount()
                logic.actions.incrementClickCount()

                logic.unmount()

                expect(mockCapture).toHaveBeenCalledWith(
                    'recording viewed with no playtime summary',
                    expect.objectContaining({
                        engagement_score: 3,
                    })
                )
            })
        })
    })

    describe('seek actions', () => {
        it('seekForward without parameter uses default jumpTimeMs (10s)', () => {
            const currentTime = 5000
            logic.actions.seekToTime(currentTime)

            const jumpTimeMs = logic.values.jumpTimeMs
            expect(jumpTimeMs).toBe(10000) // 10s * speed(1)

            logic.actions.seekForward()
            // seekForward should call seekToTime with current time + jumpTimeMs
        })

        it('seekBackward without parameter uses default jumpTimeMs (10s)', () => {
            const currentTime = 15000
            logic.actions.seekToTime(currentTime)

            const jumpTimeMs = logic.values.jumpTimeMs
            expect(jumpTimeMs).toBe(10000) // 10s * speed(1)

            logic.actions.seekBackward()
            // seekBackward should call seekToTime with current time - jumpTimeMs
        })

        it('seekForward with 1000ms parameter jumps forward 1s', () => {
            const currentTime = 5000
            logic.actions.seekToTime(currentTime)
            logic.actions.seekForward(1000)
            // seekForward should call seekToTime with current time + 1000
        })

        it('seekBackward with 1000ms parameter jumps backward 1s', () => {
            const currentTime = 5000
            logic.actions.seekToTime(currentTime)
            logic.actions.seekBackward(1000)
            // seekBackward should call seekToTime with current time - 1000
        })

        it('seekForward respects custom amount parameter', () => {
            const currentTime = 5000
            const customAmount = 2500
            logic.actions.seekToTime(currentTime)
            logic.actions.seekForward(customAmount)
            // seekForward should call seekToTime with current time + customAmount
        })

        it('seekBackward respects custom amount parameter', () => {
            const currentTime = 5000
            const customAmount = 3500
            logic.actions.seekToTime(currentTime)
            logic.actions.seekBackward(customAmount)
            // seekBackward should call seekToTime with current time - customAmount
        })

        it('default jumpTimeMs scales with playback speed', () => {
            logic.actions.setSpeed(2)

            const jumpTimeMs = logic.values.jumpTimeMs
            expect(jumpTimeMs).toBe(20000) // 10s * speed(2)

            logic.actions.seekToTime(5000)
            logic.actions.seekForward()
            // seekForward should call seekToTime with current time + 20000
        })
    })

    describe('setCurrentSegment graceful fallback', () => {
        it('starts buffering instead of tryInitReplayer when segment windowId has no snapshots', () => {
            const tryInitReplayerSpy = jest.spyOn(logic.actions, 'tryInitReplayer')
            const startBufferSpy = jest.spyOn(logic.actions, 'startBuffer')

            // Clear any calls from initialization
            tryInitReplayerSpy.mockClear()
            startBufferSpy.mockClear()

            // Segment with windowId that has no snapshots loaded
            const segmentWithNoSnapshots = {
                kind: 'window' as const,
                startTimestamp: 1000,
                endTimestamp: 2000,
                windowId: 99999, // non-existent window id
                isActive: true,
                durationMs: 1000,
            }

            logic.actions.setCurrentSegment(segmentWithNoSnapshots)

            expect(tryInitReplayerSpy).not.toHaveBeenCalled()
            expect(startBufferSpy).toHaveBeenCalled()
        })

        it('keeps current player for gap segments without calling tryInitReplayer', () => {
            const tryInitReplayerSpy = jest.spyOn(logic.actions, 'tryInitReplayer')
            const startBufferSpy = jest.spyOn(logic.actions, 'startBuffer')

            // Clear any calls from initialization
            tryInitReplayerSpy.mockClear()
            startBufferSpy.mockClear()

            const gapSegment = {
                kind: 'gap' as const,
                startTimestamp: 1000,
                endTimestamp: 2000,
                windowId: 99999,
                isActive: false,
                durationMs: 1000,
            }

            logic.actions.setCurrentSegment(gapSegment)

            expect(tryInitReplayerSpy).not.toHaveBeenCalled()
            expect(startBufferSpy).not.toHaveBeenCalled()
        })

        it('keeps current player when segment has no windowId', () => {
            const tryInitReplayerSpy = jest.spyOn(logic.actions, 'tryInitReplayer')

            // Clear any calls from initialization
            tryInitReplayerSpy.mockClear()

            const segmentWithNoWindowId = {
                kind: 'buffer' as const,
                startTimestamp: 1000,
                endTimestamp: 2000,
                windowId: undefined,
                isActive: false,
                durationMs: 1000,
            }

            logic.actions.setCurrentSegment(segmentWithNoWindowId)

            expect(tryInitReplayerSpy).not.toHaveBeenCalled()
        })
    })

    describe('exportRecordingToFile', () => {
        it.each([
            {
                description: 'exports the recording after a snapshot request that takes 20 s',
                requestMs: 20000,
                expected: 'exported',
            },
            {
                description: 'fails when a snapshot request never answers',
                requestMs: null,
                expected: 'Timeout waiting for recording to load',
            },
        ])('$description', async ({ requestMs, expected }) => {
            let releaseSnapshots = (): void => {}
            const snapshotsReleased = new Promise<void>((resolve) => {
                releaseSnapshots = resolve
            })
            jest.useFakeTimers()
            logic.unmount()
            setupSessionRecordingTest({
                getMocks: {
                    '/api/environments/:team_id/session_recordings/:id/snapshots': async ({ request }) => {
                        if (new URL(request.url).searchParams.get('source') === 'blob_v2') {
                            await snapshotsReleased
                            return new HttpResponse(snapshotsAsJSONLines())
                        }
                        return [200, { sources: [BLOB_SOURCE_V2] }]
                    },
                },
            })
            featureFlagLogic.mount()
            logic = sessionRecordingPlayerLogic({
                sessionRecordingId: '2',
                playerKey: 'test',
                blobV2PollingDisabled: true,
            })
            logic.mount()
            userLogic.actions.loadUserSuccess({
                ...MOCK_DEFAULT_USER,
                organization: {
                    ...MOCK_DEFAULT_ORGANIZATION,
                    available_product_features: [
                        { key: AvailableFeature.RECORDINGS_FILE_EXPORT, name: 'Recordings file export' },
                    ],
                },
            })
            await jest.advanceTimersByTimeAsync(1000)

            const downloadFileSpy = jest.spyOn(domUtils, 'downloadFile').mockImplementation(() => {})
            const toastSpy = jest.spyOn(lemonToast, 'promise').mockImplementation((promise) => promise.catch(() => {}))
            try {
                // The mounted player component marks the player active, which allows snapshot loading.
                logic.actions.setPlayerActive(true)
                logic.actions.exportRecordingToFile()
                const exportOutcome = (toastSpy.mock.calls[0][0] as Promise<void>).then(
                    () => 'exported',
                    (error: Error) => error.message
                )

                await jest.advanceTimersByTimeAsync(requestMs ?? 125000)
                if (requestMs !== null) {
                    releaseSnapshots()
                }
                await jest.advanceTimersByTimeAsync(5000)

                expect(await exportOutcome).toBe(expected)
            } finally {
                toastSpy.mockRestore()
                downloadFileSpy.mockRestore()
                jest.useRealTimers()
            }
        })
    })

    describe('exportRecording', () => {
        it('uses the player skip-inactivity setting', () => {
            // setRootFrame clears innerHTML, so append the iframe after it runs
            const rootFrame = document.createElement('div')
            logic.actions.setRootFrame(rootFrame)
            rootFrame.appendChild(document.createElement('iframe'))

            playerSettingsLogic.actions.setSkipInactivitySetting(false)

            const startReplayExportSpy = jest.spyOn(logic.actions, 'startReplayExport')
            logic.actions.exportRecording(ExporterFormat.MP4, 0, SessionRecordingPlayerMode.Video, 3600)

            expect(startReplayExportSpy).toHaveBeenCalledTimes(1)
            expect(startReplayExportSpy.mock.calls[0]?.[5]?.skip_inactivity).toBe(false)
            startReplayExportSpy.mockRestore()
        })
    })
})
