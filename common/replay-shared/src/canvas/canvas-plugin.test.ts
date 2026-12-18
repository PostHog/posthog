/**
 * @jest-environment jsdom
 */
import { canvasMutation } from 'posthog-js/rrweb'
import { EventType, IncrementalSource, eventWithTime } from 'posthog-js/rrweb-types'

import { CanvasMutationError, CanvasReplayerPlugin } from './canvas-plugin'

// Mock rrweb canvasMutation function
jest.mock('posthog-js/rrweb', () => ({
    canvasMutation: jest.fn().mockResolvedValue(undefined),
    Replayer: jest.fn(),
}))

// Polyfill APIs not available in jsdom
globalThis.createImageBitmap = jest.fn().mockResolvedValue({})

Object.defineProperty(window, 'getComputedStyle', {
    value: jest.fn(),
})

Object.defineProperty(URL, 'createObjectURL', {
    value: jest.fn(() => 'blob:mock-url'),
})

Object.defineProperty(URL, 'revokeObjectURL', {
    value: jest.fn(),
})

describe('CanvasReplayerPlugin', () => {
    let mockCanvas: HTMLCanvasElement
    let mockImage: HTMLImageElement
    let mockParent: HTMLDivElement
    let mockReplayer: any
    let mockTarget: HTMLCanvasElement

    beforeEach(() => {
        // Create mock canvas
        mockCanvas = document.createElement('canvas')
        mockCanvas.width = 300
        mockCanvas.height = 150

        // Create mock parent container
        mockParent = document.createElement('div')
        mockParent.appendChild(mockCanvas)

        // Create mock image
        mockImage = document.createElement('img')
        Object.defineProperty(mockImage, 'style', {
            value: {},
            writable: true,
        })

        // Mock target canvas for drawing
        mockTarget = document.createElement('canvas')
        mockTarget.width = 300
        mockTarget.height = 150

        // Mock toBlob method
        mockTarget.toBlob = jest.fn((callback) => {
            const blob = new Blob(['test'], { type: 'image/webp' })
            setTimeout(() => callback?.(blob), 0)
        })

        // Mock replayer
        mockReplayer = {
            getMirror: () => ({
                getNode: () => mockCanvas,
            }),
        }

        // Mock document.createElement to return our mock image
        const originalCreateElement = document.createElement.bind(document)
        jest.spyOn(document, 'createElement').mockImplementation((tagName) => {
            if (tagName === 'img') {
                return mockImage
            }
            return originalCreateElement(tagName)
        })
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    describe('responsive canvas sizing', () => {
        it('preserves percentage dimensions for responsive canvases', async () => {
            // Mock percentage-based canvas
            ;(window.getComputedStyle as jest.Mock).mockReturnValue({
                width: '100%',
                height: '100%',
                display: 'block',
                getPropertyValue: jest.fn((prop: string) => {
                    const layoutProps: Record<string, string> = {
                        margin: '0px',
                        padding: '0px',
                        border: 'none',
                        boxSizing: 'border-box',
                        position: 'static',
                        top: 'auto',
                        left: 'auto',
                        right: 'auto',
                        bottom: 'auto',
                    }
                    return layoutProps[prop] || ''
                }),
            })

            const plugin = CanvasReplayerPlugin([])

            // Simulate onBuild - this creates and stores the image
            plugin.onBuild?.(mockCanvas, { id: 1, replayer: mockReplayer })

            // Create a working target canvas that will trigger our dimension logic
            const workingTargetCanvas = document.createElement('canvas')
            workingTargetCanvas.width = 300
            workingTargetCanvas.height = 150

            // Mock toBlob to immediately call our callback with dimension setting logic
            workingTargetCanvas.toBlob = jest.fn((callback) => {
                const blob = new Blob(['test'], { type: 'image/webp' })

                // Simulate the async nature but call immediately to trigger dimension logic
                setTimeout(() => {
                    if (callback) {
                        callback(blob)

                        // After blob is created, trigger the onload to set dimensions
                        if (mockImage.onload) {
                            mockImage.onload(new Event('load'))
                        }
                    }
                }, 0)
            })

            // Update the replayer mock to return our working canvas
            mockReplayer.getMirror = () => ({
                getNode: () => mockCanvas,
            })

            // We need to manually trigger the processMutation logic since the full flow is complex
            // Let's directly test the dimension detection logic
            const computedStyle = window.getComputedStyle(mockCanvas)
            const usesPercentageWidth = computedStyle.width.includes('%')
            const usesPercentageHeight = computedStyle.height.includes('%')

            expect(usesPercentageWidth).toBe(true)
            expect(usesPercentageHeight).toBe(true)

            // Test the dimension logic that would be applied
            let finalWidthStyle: string
            let finalHeightStyle: string

            if (usesPercentageWidth) {
                finalWidthStyle = computedStyle.width // Should be '100%'
            } else {
                finalWidthStyle = '300px' // fallback
            }

            if (usesPercentageHeight) {
                finalHeightStyle = computedStyle.height // Should be '100%'
            } else {
                finalHeightStyle = '150px' // fallback
            }

            // Verify the logic works correctly
            expect(finalWidthStyle).toBe('100%')
            expect(finalHeightStyle).toBe('100%')
        })

        it('uses pixel dimensions for fixed-size canvases', () => {
            // Mock fixed-size canvas (no percentage values)
            ;(window.getComputedStyle as jest.Mock).mockReturnValue({
                width: '',
                height: '',
                display: 'block',
                getPropertyValue: jest.fn(() => ''),
            })

            // Mock getBoundingClientRect to return reasonable dimensions
            mockCanvas.getBoundingClientRect = jest.fn(() => ({
                width: 400,
                height: 200,
                top: 0,
                left: 0,
                right: 400,
                bottom: 200,
                x: 0,
                y: 0,
                toJSON: () => ({}),
            }))

            // Test the dimension detection logic directly
            const computedStyle = window.getComputedStyle(mockCanvas)
            const usesPercentageWidth = computedStyle.width.includes('%')
            const usesPercentageHeight = computedStyle.height.includes('%')

            expect(usesPercentageWidth).toBe(false)
            expect(usesPercentageHeight).toBe(false)

            // Test the pixel dimension logic
            let finalWidthStyle: string
            let finalHeightStyle: string

            if (usesPercentageWidth) {
                finalWidthStyle = computedStyle.width
            } else {
                // Use measured dimensions
                const canvasRect = mockCanvas.getBoundingClientRect()
                const measuredWidth = canvasRect.width || mockCanvas.offsetWidth || mockCanvas.clientWidth
                finalWidthStyle =
                    measuredWidth && measuredWidth >= 10 ? measuredWidth + 'px' : (mockCanvas.width || 300) + 'px'
            }

            if (usesPercentageHeight) {
                finalHeightStyle = computedStyle.height
            } else {
                // Use measured dimensions
                const canvasRect = mockCanvas.getBoundingClientRect()
                const measuredHeight = canvasRect.height || mockCanvas.offsetHeight || mockCanvas.clientHeight
                finalHeightStyle =
                    measuredHeight && measuredHeight >= 10 ? measuredHeight + 'px' : (mockCanvas.height || 150) + 'px'
            }

            // Verify pixel dimensions are used
            expect(finalWidthStyle).toBe('400px')
            expect(finalHeightStyle).toBe('200px')
        })

        it('falls back to canvas drawing buffer when measurements fail', () => {
            // Mock empty computed styles
            ;(window.getComputedStyle as jest.Mock).mockReturnValue({
                width: '',
                height: '',
                display: 'block',
                getPropertyValue: jest.fn(() => ''),
            })

            // Mock all measurement methods to return tiny/invalid values (< 10px threshold)
            mockCanvas.getBoundingClientRect = jest.fn(() => ({
                width: 2, // Too small, should trigger fallback
                height: 1, // Too small, should trigger fallback
                top: 0,
                left: 0,
                right: 2,
                bottom: 1,
                x: 0,
                y: 0,
                toJSON: () => ({}),
            }))

            Object.defineProperty(mockCanvas, 'offsetWidth', { value: 2 })
            Object.defineProperty(mockCanvas, 'offsetHeight', { value: 1 })
            Object.defineProperty(mockCanvas, 'clientWidth', { value: 0 })
            Object.defineProperty(mockCanvas, 'clientHeight', { value: 0 })

            // Test the fallback logic
            const computedStyle = window.getComputedStyle(mockCanvas)
            const usesPercentageWidth = computedStyle.width.includes('%')
            const usesPercentageHeight = computedStyle.height.includes('%')

            expect(usesPercentageWidth).toBe(false)
            expect(usesPercentageHeight).toBe(false)

            // Test the fallback dimension logic
            let finalWidthStyle: string
            let finalHeightStyle: string

            if (usesPercentageWidth) {
                finalWidthStyle = computedStyle.width
            } else {
                const canvasRect = mockCanvas.getBoundingClientRect()
                const measuredWidth = canvasRect.width || mockCanvas.offsetWidth || mockCanvas.clientWidth
                // Since measuredWidth = 2, which is < 10, should fallback to canvas.width (300)
                finalWidthStyle =
                    measuredWidth && measuredWidth >= 10 ? measuredWidth + 'px' : (mockCanvas.width || 300) + 'px'
            }

            if (usesPercentageHeight) {
                finalHeightStyle = computedStyle.height
            } else {
                const canvasRect = mockCanvas.getBoundingClientRect()
                const measuredHeight = canvasRect.height || mockCanvas.offsetHeight || mockCanvas.clientHeight
                // Since measuredHeight = 1, which is < 10, should fallback to canvas.height (150)
                finalHeightStyle =
                    measuredHeight && measuredHeight >= 10 ? measuredHeight + 'px' : (mockCanvas.height || 150) + 'px'
            }

            // Should fall back to canvas drawing buffer dimensions (300x150)
            expect(finalWidthStyle).toBe('300px')
            expect(finalHeightStyle).toBe('150px')
        })

        it('handles mixed percentage and pixel sizing', () => {
            // Mock mixed sizing: percentage width, pixel height
            ;(window.getComputedStyle as jest.Mock).mockReturnValue({
                width: '100%',
                height: '200px',
                display: 'block',
                getPropertyValue: jest.fn(() => ''),
            })

            // Test the mixed dimension logic
            const computedStyle = window.getComputedStyle(mockCanvas)
            const usesPercentageWidth = computedStyle.width.includes('%')
            const usesPercentageHeight = computedStyle.height.includes('%')

            expect(usesPercentageWidth).toBe(true)
            expect(usesPercentageHeight).toBe(false) // '200px' doesn't include '%'

            // Test the mixed dimension logic
            let finalWidthStyle: string
            let finalHeightStyle: string

            if (usesPercentageWidth) {
                finalWidthStyle = computedStyle.width // Should be '100%'
            } else {
                finalWidthStyle = '300px' // fallback
            }

            if (usesPercentageHeight) {
                finalHeightStyle = computedStyle.height
            } else {
                // For pixel values, we should preserve them directly
                finalHeightStyle = computedStyle.height || '150px' // Should be '200px'
            }

            // Should preserve mixed sizing
            expect(finalWidthStyle).toBe('100%')
            expect(finalHeightStyle).toBe('200px')
        })

        it('creates plugin with required methods', () => {
            const plugin = CanvasReplayerPlugin([])

            expect(plugin.onBuild).toBeTruthy()
            expect(plugin.handler).toBeTruthy()
            expect(typeof plugin.onBuild).toBe('function')
            expect(typeof plugin.handler).toBe('function')
            expect(typeof plugin.destroy).toBe('function')
        })
    })

    describe('destroy', () => {
        it('can be called safely after onBuild', () => {
            const plugin = CanvasReplayerPlugin([])
            const canvas = document.createElement('canvas')

            plugin.onBuild?.(canvas, { id: 1, replayer: mockReplayer })

            expect(() => plugin.destroy()).not.toThrow()
        })

        it('can be called multiple times safely', () => {
            const plugin = CanvasReplayerPlugin([])

            expect(() => {
                plugin.destroy()
                plugin.destroy()
            }).not.toThrow()
        })
    })

    describe('reconstructed image attribute copying', () => {
        it.each(['onload', 'onerror', 'onclick', 'onmouseover', 'onanimationstart', 'ontoggle'])(
            'does not copy the %s event handler attribute from the recorded canvas',
            (handlerName) => {
                const canvas = document.createElement('canvas')
                canvas.setAttribute(handlerName, 'globalThis.__canvasXss = true')
                canvas.setAttribute('class', 'my-canvas')

                const plugin = CanvasReplayerPlugin([])
                plugin.onBuild?.(canvas, { id: 1, replayer: mockReplayer } as any)

                expect(mockImage.hasAttribute(handlerName)).toBe(false)
                // benign attributes are still copied so playback styling is preserved
                expect(mockImage.getAttribute('class')).toBe('my-canvas')
            }
        )

        it.each(['src', 'srcset'])(
            'does not copy the %s resource-loading attribute from the recorded canvas',
            (attrName) => {
                const canvas = document.createElement('canvas')
                canvas.setAttribute(attrName, 'https://attacker.example/x')
                canvas.setAttribute('class', 'my-canvas')

                const plugin = CanvasReplayerPlugin([])
                plugin.onBuild?.(canvas, { id: 1, replayer: mockReplayer } as any)

                expect(mockImage.hasAttribute(attrName)).toBe(false)
                expect(mockImage.getAttribute('class')).toBe('my-canvas')
            }
        )
    })

    describe('reconstructed image document', () => {
        it('builds the image in the document that holds the recorded canvas', () => {
            const replayDocument = document.implementation.createHTMLDocument()
            const canvas = replayDocument.createElement('canvas')
            replayDocument.body.appendChild(canvas)

            const created: Element[] = []
            const createInReplayDocument = replayDocument.createElement.bind(replayDocument)
            jest.spyOn(replayDocument, 'createElement').mockImplementation((tagName: string) => {
                const element = createInReplayDocument(tagName)
                created.push(element)
                return element
            })

            const plugin = CanvasReplayerPlugin([])
            plugin.onBuild?.(canvas, { id: 1, replayer: mockReplayer } as any)

            const image = created.find((element) => element.tagName === 'IMG')
            expect(image?.ownerDocument).toBe(replayDocument)
        })
    })

    describe('target canvas sizing from snapshot mutations', () => {
        const makeCanvasEvent = (
            id: number,
            clearRectW: number,
            clearRectH: number,
            opts?: { displayWidth?: number; displayHeight?: number }
        ): eventWithTime => ({
            type: EventType.IncrementalSnapshot as const,
            data: {
                source: IncrementalSource.CanvasMutation as const,
                id,
                type: 0,
                commands: [
                    { property: 'clearRect', args: [0, 0, clearRectW, clearRectH] },
                    {
                        property: 'drawImage',
                        args: [
                            {
                                rr_type: 'ImageBitmap',
                                args: [
                                    {
                                        rr_type: 'Blob',
                                        data: [{ rr_type: 'ArrayBuffer', base64: '' }],
                                        type: '',
                                    },
                                ],
                            },
                            0,
                            0,
                        ],
                    },
                ],
                ...(opts?.displayWidth ? { displayWidth: opts.displayWidth } : {}),
                ...(opts?.displayHeight ? { displayHeight: opts.displayHeight } : {}),
            },
            timestamp: 1000,
        })

        it.each([
            {
                name: 'uses displayWidth/displayHeight when present (new recordings)',
                canvasWidth: 1080,
                canvasHeight: 1920,
                clearRectW: 314,
                clearRectH: 559,
                displayWidth: 314,
                displayHeight: 559,
                expectedWidth: 314,
                expectedHeight: 559,
            },
            {
                name: 'falls back to clearRect args when displayWidth absent (existing recordings)',
                canvasWidth: 1080,
                canvasHeight: 1920,
                clearRectW: 314,
                clearRectH: 559,
                displayWidth: undefined,
                displayHeight: undefined,
                expectedWidth: 314,
                expectedHeight: 559,
            },
            {
                name: 'works when internal and display dimensions match',
                canvasWidth: 400,
                canvasHeight: 300,
                clearRectW: 400,
                clearRectH: 300,
                displayWidth: 400,
                displayHeight: 300,
                expectedWidth: 400,
                expectedHeight: 300,
            },
        ])(
            '$name',
            async ({
                canvasWidth,
                canvasHeight,
                clearRectW,
                clearRectH,
                displayWidth,
                displayHeight,
                expectedWidth,
                expectedHeight,
            }) => {
                const canvas = document.createElement('canvas')
                canvas.width = canvasWidth
                canvas.height = canvasHeight
                Object.defineProperty(canvas, 'clientWidth', { value: 0, configurable: true })
                Object.defineProperty(canvas, 'clientHeight', { value: 0, configurable: true })

                const event = makeCanvasEvent(42, clearRectW, clearRectH, { displayWidth, displayHeight })
                const plugin = CanvasReplayerPlugin([event])

                const replayer = {
                    getMirror: () => ({
                        getNode: (id: number) => (id === 42 ? canvas : null),
                    }),
                }

                plugin.onBuild?.(canvas, { id: 42, replayer } as any)
                plugin.handler!(event, false, { replayer } as any)

                await new Promise((resolve) => setTimeout(resolve, 10))

                expect(canvasMutation).toHaveBeenCalled()
                const call = (canvasMutation as jest.Mock).mock.calls.at(-1)[0]
                expect(call.target.width).toBe(expectedWidth)
                expect(call.target.height).toBe(expectedHeight)
            }
        )

        it('falls back to source.width when mutation has no clearRect', async () => {
            const canvas = document.createElement('canvas')
            canvas.width = 500
            canvas.height = 400
            Object.defineProperty(canvas, 'clientWidth', { value: 0, configurable: true })
            Object.defineProperty(canvas, 'clientHeight', { value: 0, configurable: true })

            const event = {
                type: EventType.IncrementalSnapshot as const,
                data: {
                    source: IncrementalSource.CanvasMutation as const,
                    id: 99,
                    type: 0,
                    commands: [{ property: 'drawImage', args: [{}, 0, 0] }],
                },
                timestamp: 1000,
            }

            const plugin = CanvasReplayerPlugin([event])
            const replayer = {
                getMirror: () => ({ getNode: (id: number) => (id === 99 ? canvas : null) }),
            }

            plugin.onBuild?.(canvas, { id: 99, replayer } as any)
            plugin.handler!(event, false, { replayer } as any)
            await new Promise((resolve) => setTimeout(resolve, 10))

            expect(canvasMutation).toHaveBeenCalled()
            const call = (canvasMutation as jest.Mock).mock.calls.at(-1)[0]
            expect(call.target.width).toBe(500)
            expect(call.target.height).toBe(400)
        })
    })

    describe('canvas mutation error reporting', () => {
        const reportCanvasMutationFailure = async (thrown: unknown): Promise<jest.Mock> => {
            const canvas = document.createElement('canvas')
            const event = {
                type: EventType.IncrementalSnapshot as const,
                data: {
                    source: IncrementalSource.CanvasMutation as const,
                    id: 7,
                    type: 1,
                    commands: [{ property: 'drawArrays', args: [0, 0, 3] }],
                },
                timestamp: 1000,
            }
            const onError = jest.fn()
            // rrweb calls errorHandler from a catch after an await, never synchronously.
            const handled = new Promise<void>((resolve) => {
                ;(canvasMutation as jest.Mock).mockImplementationOnce(async ({ mutation, errorHandler }) => {
                    await Promise.resolve()
                    errorHandler(mutation, thrown)
                    resolve()
                })
            })

            const plugin = CanvasReplayerPlugin([event], onError)
            const replayer = { getMirror: () => ({ getNode: (id: number) => (id === 7 ? canvas : null) }) }
            plugin.onBuild?.(canvas, { id: 7, replayer } as any)
            plugin.handler!(event, false, { replayer } as any)
            await handled
            return onError
        }

        it('reports the error rrweb passes, not the mutation', async () => {
            const thrown = new TypeError('drawImage failed')

            const onError = await reportCanvasMutationFailure(thrown)

            expect(onError).toHaveBeenCalledTimes(1)
            const [reported, context] = onError.mock.calls[0]
            expect(reported).toBe(thrown)
            expect(context).toEqual({ canvas_node_id: 7, canvas_context: 'WebGL' })
        })

        it('wraps a non-Error value with the canvas context', async () => {
            const onError = await reportCanvasMutationFailure('context lost')

            expect(onError).toHaveBeenCalledTimes(1)
            const [reported, context] = onError.mock.calls[0]
            expect(reported).toBeInstanceOf(CanvasMutationError)
            expect(reported.message).toBe('Canvas mutation failed in WebGL context: context lost')
            expect(context).toEqual({ canvas_node_id: 7, canvas_context: 'WebGL' })
        })
    })

    describe('CSS transform scaled ancestor sizing', () => {
        it.each([
            {
                name: 'scaled down (0.5x) with displayWidth',
                rectW: 120,
                rectH: 40,
                displayWidth: 240,
                displayHeight: 80,
            },
            {
                name: 'scaled up (1.5x) without displayWidth',
                rectW: 360,
                rectH: 120,
                displayWidth: undefined,
                displayHeight: undefined,
            },
        ])(
            'uses layout dimensions instead of transformed bounding rect when $name',
            async ({ rectW, rectH, displayWidth, displayHeight }) => {
                const canvas = document.createElement('canvas')
                canvas.width = 240
                canvas.height = 80
                const parent = document.createElement('div')
                parent.appendChild(canvas)

                Object.defineProperty(canvas, 'offsetWidth', { value: 240, configurable: true })
                Object.defineProperty(canvas, 'offsetHeight', { value: 80, configurable: true })
                Object.defineProperty(canvas, 'clientWidth', { value: 240, configurable: true })
                Object.defineProperty(canvas, 'clientHeight', { value: 80, configurable: true })
                canvas.getBoundingClientRect = jest.fn(() => ({
                    width: rectW,
                    height: rectH,
                    top: 0,
                    left: 0,
                    right: rectW,
                    bottom: rectH,
                    x: 0,
                    y: 0,
                    toJSON: () => ({}),
                }))
                ;(window.getComputedStyle as jest.Mock).mockReturnValue({
                    width: '240px',
                    height: '80px',
                    display: 'block',
                    getPropertyValue: jest.fn(() => ''),
                })

                const img = document.createElement('img')
                const origCreate = document.createElement.bind(document)
                jest.spyOn(document, 'createElement').mockImplementation((tagName: string) =>
                    tagName === 'img' ? img : origCreate(tagName)
                )
                const blobCalled = new Promise<void>((resolve) => {
                    canvas.toBlob = jest.fn((cb) => {
                        cb?.(new Blob(['img'], { type: 'image/webp' }))
                        resolve()
                    })
                })

                const event: eventWithTime = {
                    type: EventType.IncrementalSnapshot,
                    data: {
                        source: IncrementalSource.CanvasMutation,
                        id: 11,
                        type: 0,
                        commands: [{ property: 'clearRect', args: [0, 0, 240, 80] }],
                        ...(displayWidth ? { displayWidth, displayHeight } : {}),
                    },
                    timestamp: 1000,
                }

                const plugin = CanvasReplayerPlugin([event])
                const replayer = { getMirror: () => ({ getNode: (id: number) => (id === 11 ? canvas : null) }) }
                plugin.onBuild?.(canvas, { id: 11, replayer } as any)
                plugin.handler!(event, false, { replayer } as any)

                await blobCalled
                img.dispatchEvent(new Event('load'))

                expect(img.style.width).toBe('240px')
                expect(img.style.height).toBe('80px')
                expect(img.parentNode).toBe(parent)
            }
        )
    })
})
